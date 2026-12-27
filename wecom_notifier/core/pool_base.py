"""
Webhook 池基类 - 通用调度逻辑

提供平台无关的消息调度能力：
- 全局消息队列（保证顺序）
- 单线程调度器（串行处理）
- 智能 webhook 选择（最空闲优先）
- 自动容错和恢复

平台特定逻辑通过抽象方法由子类实现。
"""
import queue
import threading
import time
from abc import ABC, abstractmethod
from typing import List, Optional, Set, Tuple, Any, TYPE_CHECKING

from wecom_notifier.core.protocols import SenderProtocol, MessageConverterProtocol
from wecom_notifier.core.segmenter import MessageSegmenter, MessageSegmentOversizeError
from wecom_notifier.core.models import Message, SendResult, SegmentInfo
from wecom_notifier.core.logger import get_logger
from wecom_notifier.core.exceptions import NotificationError
from wecom_notifier.core.webhook_identity import webhook_identity

if TYPE_CHECKING:
    from wecom_notifier.webhook_resource import WebhookResource
    from wecom_notifier.core.moderation import ContentModerator


class AllWebhooksUnavailableError(NotificationError):
    """所有 webhook 都不可用"""
    pass


class WebhookPoolBase(ABC):
    """
    Webhook 池基类

    提供通用的调度逻辑，平台特定行为由子类实现。

    使用方式:
        class MyPlatformPool(WebhookPoolBase):
            def should_skip_segmentation(self, msg_type):
                return msg_type == "image"

            def should_skip_moderation(self, msg_type):
                return msg_type == "image"

            def _post_send_hook(self, message, used_webhooks):
                # 平台特定后处理
                return True
    """

    def __init__(
        self,
        resources: List["WebhookResource"],
        sender: SenderProtocol,
        segmenter: MessageSegmenter,
        converter: MessageConverterProtocol,
        content_moderator: Optional["ContentModerator"] = None
    ):
        """
        初始化 Webhook 池

        Args:
            resources: Webhook 资源列表
            sender: 实现 SenderProtocol 的发送器
            segmenter: 消息分段器
            converter: 实现 MessageConverterProtocol 的消息转换器
            content_moderator: 内容审核器（可选）
        """
        self.logger = get_logger()
        self.resources = resources
        self.sender = sender
        self.segmenter = segmenter
        self.converter = converter
        self.content_moderator = content_moderator

        if not self.resources:
            raise ValueError("Webhook pool must have at least one resource")

        # 消息队列
        self.message_queue: queue.Queue = queue.Queue()

        self._pending_results = set()
        self._active_result: Optional[SendResult] = None
        self._lock = threading.Lock()

        # 停止标志
        self._stop_flag = threading.Event()

        # 调度线程
        self.scheduler_thread = threading.Thread(
            target=self._schedule_messages,
            daemon=True
        )
        self.scheduler_thread.start()

        self.logger.info(f"WebhookPoolBase initialized with {len(self.resources)} webhooks")

    def enqueue(self, message: Message) -> SendResult:
        """
        将消息加入队列

        Args:
            message: 消息对象

        Returns:
            SendResult: 发送结果对象
        """
        result = SendResult(message.id)
        with self._lock:
            if self._stop_flag.is_set():
                result.mark_failed("Notifier has been stopped")
                return result
            self._pending_results.add(result)
            self.message_queue.put((message, result))

        self.logger.debug(f"Message {message.id} enqueued to pool (type={message.msg_type})")
        return result

    def _schedule_messages(self):
        """调度线程 - 串行处理消息"""
        self.logger.info("WebhookPoolBase scheduler thread started")

        while True:
            item = self.message_queue.get()
            try:
                if item is None:
                    return
                message, result = item
                if result.wait(0):
                    continue
                try:
                    error = self._process_message(message, result)
                except Exception as e:
                    self.logger.error(
                        f"Error processing message {message.id} ({type(e).__name__})"
                    )
                    error = f"Internal error ({type(e).__name__})"
                with self._lock:
                    if error is not None and result in self._pending_results:
                        self._pending_results.remove(result)
                        result.mark_failed(error)
            finally:
                self.message_queue.task_done()

    def _process_message(self, message: Message, result: SendResult) -> Optional[str]:
        """
        处理单条消息（通用流程）；提交成功结果，或返回失败原因。

        流程:
        1. 分段（可由子类跳过）
        2. 审核（可由子类跳过）
        3. 发送每个分段
        4. 平台特定后处理
        """
        # _active_result 供子类钩子在无权访问 result 的位置查询当前消息的中止状态。
        self._active_result = result
        try:
            native_sender = getattr(self, "_native_sender", self.sender)
            abort_scope = getattr(type(native_sender), "abort_scope", None)
            if abort_scope is None:
                return self._process_message_body(message, result)
            with abort_scope(native_sender, lambda: result.wait(0)):
                return self._process_message_body(message, result)
        finally:
            self._active_result = None

    def _should_abort_current_message(self) -> bool:
        """当前正在处理的消息是否已进入停机失败终态。"""
        return bool(self._active_result is not None and self._active_result.wait(0))

    def _process_message_body(self, message: Message, result: SendResult) -> Optional[str]:
        self.logger.info(f"Processing message {message.id} in pool (type={message.msg_type})")

        # 先审核整条原文；跨硬切点的命中不能交给分段审核。
        if (self.content_moderator and
            self.content_moderator.enabled and
            not self.should_skip_moderation(message.msg_type)):
            content = self.content_moderator.moderate(
                content=message.content, message_id=message.id, msg_type=message.msg_type
            )
            if content is None:
                self.logger.warning(f"Message {message.id} blocked by content moderator in pool")
                if not result.wait(0):
                    self._send_block_alert(message, SegmentInfo(message.content, True, True), result)
                return "Content blocked by moderator"
            if content != message.content:
                from copy import copy

                message = copy(message)
                message.content = content

        # 本地不可行计划在任何发送前显式失败。
        try:
            segments = self._get_segments(message)
        except MessageSegmentOversizeError as error:
            return str(error)
        total_segments = len(segments)
        self.logger.debug(f"Message {message.id} split into {total_segments} segments")

        # 记录使用的 webhooks
        used_webhooks: Set[str] = set()

        # 3. 发送每个分段
        for i, segment in enumerate(segments):
            if result.wait(0):
                return None
            msg_type, content, metadata = self._prepare_segment_params(message, segment, i)
            url, error = self._send_with_failover(
                lambda url: self.sender.send(url, msg_type, content, metadata)
            )
            if url is None:
                return f"Segment {i + 1}/{total_segments} {error}"
            used_webhooks.add(url)

            # 分段间延迟
            if i < total_segments - 1:
                if result.wait(0):
                    return None
                time.sleep(message.segment_interval / 1000.0)

        # 4. 平台特定后处理
        if result.wait(0):
            return None
        post_success = self._post_send_hook(message, used_webhooks)
        if not post_success:
            return "Post-send hook failed"

        # 所有分段发送成功
        self.logger.info(
            f"Message {message.id} sent successfully ({total_segments} segments, "
            f"{len(used_webhooks)} webhooks)"
        )

        with self._lock:
            if result in self._pending_results:
                self._pending_results.remove(result)
                result.used_webhooks = list(used_webhooks)
                result.segment_count = total_segments
                result.mark_success()
        return None

    def _get_segments(self, message: Message) -> List[SegmentInfo]:
        """
        获取消息分段

        如果子类指定跳过分段，则返回单个分段。
        """
        if self.should_skip_segmentation(message.msg_type):
            return [SegmentInfo(content=message.content, is_first=True, is_last=True)]

        return self.segmenter._segment_bounded(
            message.content,
            message.msg_type,
            self._segment_budget(message.msg_type),
        )

    def _segment_budget(self, msg_type: str) -> int:
        return self.segmenter.max_bytes

    def _moderate_segments(
        self,
        message: Message,
        segments: List[SegmentInfo],
        result: SendResult
    ) -> Optional[List[SegmentInfo]]:
        """
        审核分段内容

        Returns:
            审核后的分段列表，如果被拒绝则返回 None
        """
        moderated_segments = []

        for segment in segments:
            review_content = self.segmenter._review_content(segment)
            moderated_content = self.content_moderator.moderate(
                content=review_content,
                message_id=message.id,
                msg_type=message.msg_type
            )

            if moderated_content is None:
                # 被拒绝
                self.logger.warning(
                    f"Message {message.id} blocked by content moderator in pool"
                )
                self._send_block_alert(message, SegmentInfo(
                    review_content,
                    is_first=segment.is_first,
                    is_last=segment.is_last,
                ), result)
                return None

            moderated_segments.append(SegmentInfo(
                moderated_content,
                is_first=segment.is_first,
                is_last=segment.is_last,
                page_number=None,
                total_pages=None,
            ))

        return self.segmenter._segment_reviewed(
            moderated_segments,
            message.msg_type,
            self._segment_budget(message.msg_type),
        )

    def _send_block_alert(self, message: Message, segment: SegmentInfo, result: SendResult):
        """发送审核拒绝提示"""
        alert_msg = self.content_moderator.create_block_alert(
            segment.content, message.id
        )

        try:
            msg_type, content, metadata = self.converter.prepare_send_params(
                msg_type="text", content=alert_msg, message_metadata={}
            )
            if not result.wait(0):
                _, error = self._send_with_failover(
                    lambda url: self.sender.send(url, msg_type, content, metadata)
                )
                if error:
                    self.logger.error(f"Failed to send block alert: {error}")
        except Exception as e:
            self.logger.error(
                f"Failed to send block alert ({type(e).__name__})"
            )

    def _prepare_segment_params(
        self,
        message: Message,
        segment: SegmentInfo,
        segment_index: int
    ) -> Tuple[str, Any, dict]:
        """
        准备分段发送参数

        子类可覆盖此方法以自定义参数准备逻辑。
        """
        # 构建消息元数据
        message_metadata = self._build_message_metadata(message, segment_index)

        # 使用转换器
        return self.converter.prepare_send_params(
            msg_type=message.msg_type,
            content=segment.content,
            message_metadata=message_metadata
        )

    def _build_message_metadata(self, message: Message, segment_index: int) -> dict:
        """
        构建消息元数据

        子类可覆盖此方法以添加平台特定的元数据。
        """
        metadata = {
            "mention_all": message.mention_all and segment_index == 0,
        }

        # 添加平台扩展数据
        if hasattr(message, "platform_extras") and message.platform_extras:
            metadata.update(message.platform_extras)

        return metadata

    _rate_limit_max_retries = 0

    def _send_attempt(self, webhook, send):
        """平台可返回传输层归因；无归因时按普通可换址故障处理。"""
        success, error = send(webhook.url)
        return success, error, None

    def _send_with_failover(self, send):
        """发送一次逻辑消息（正文分段或附加通知），按错误归因选路。"""
        attempted, failed = set(), set()
        retries = self._rate_limit_max_retries
        rate_limited = False
        first_error = None
        candidates = self.resources
        wait = True
        result = self._active_result
        assert result is not None  # 发送与附加通知都在当前消息的调度作用域内。
        while not result.wait(0):
            try:
                webhook = self._select_best_webhook(result, candidates, wait=wait)
            except AllWebhooksUnavailableError as error:
                return None, str(error)
            if webhook is None:
                candidates = [w for w in self.resources if w.url not in failed]
                if not (rate_limited and retries > 0 and candidates):
                    return None, f"failed on all webhooks: {first_error}"
                retries -= 1
                wait = True
                continue
            if self._should_abort_current_message():
                break
            success, error, kind = self._send_attempt(webhook, send)
            if success:
                webhook.mark_success()
                return webhook.url, None
            if self._should_abort_current_message():
                break
            safe_error = error or "send failed"
            identity = webhook_identity(webhook.url)
            if kind == "content":
                self.logger.warning(f"POOL-CONTENT-ERROR-FASTFAIL webhook_id={identity}: {safe_error}")
                return None, f"rejected: {safe_error}"

            self.logger.warning(f"Send failed via webhook_id={identity}: {safe_error}")
            first_error = first_error or safe_error
            attempted.add(webhook.url)
            if kind == "rate_limit":
                rate_limited = True  # 传输层已锁定配额，不累加故障次数。
            else:
                webhook.mark_failure()
                failed.add(webhook.url)

            candidates = [w for w in self.resources if w.url not in attempted]
            wait = False

        return None, "stopped while waiting for webhook"

    @staticmethod
    def _quota_wait(limiter) -> float:
        relative_wait = getattr(limiter, "get_wait_time", None)
        if relative_wait is not None:
            return relative_wait()
        if limiter.get_available_count() > 0:
            return 0.0
        next_available = getattr(limiter, "get_next_available_time", None)
        if next_available is not None:
            return max(0.01, next_available() - time.time())
        # 旧协议未声明下一次可用时刻；轮询计数，不在不可用时阻塞调用 acquire()。
        return 0.05

    def _select_best_webhook(self, result: SendResult, resources=None, *, wait=True) -> Optional["WebhookResource"]:
        """选择并占用配额；已接受消息只在结果进入终态后取消等待。"""
        resources = self.resources if resources is None else resources
        while not result.wait(0):
            ready = [w for w in resources if w.is_available() and w.rate_limiter.get_available_count() > 0]
            for webhook in sorted(ready, key=lambda w: w.get_priority_score(), reverse=True):
                limiter = webhook.rate_limiter
                # 原子占位可避免共享配额选路快照失效；旧协议只保证无参数的 acquire()。
                try_acquire = getattr(type(limiter), "try_acquire", None)
                if try_acquire is None:
                    limiter.acquire()
                    return webhook
                if try_acquire(limiter):
                    return webhook
            if not wait:
                return None
            delay = min(max(w.get_cooldown_remaining(), self._quota_wait(w.rate_limiter)) for w in resources)
            if delay > 0 and result.wait(delay):
                break
        raise AllWebhooksUnavailableError("Stopped while waiting for available webhook")

    def stop(self):
        """停止池"""
        self.logger.info("Stopping WebhookPool")
        with self._lock:
            if not self._stop_flag.is_set():
                self._stop_flag.set()
                self.message_queue.put(None)  # 哨兵排在所有已接受的消息后面
        self.scheduler_thread.join(timeout=5)
        if not self.scheduler_thread.is_alive():
            return True, None
        error = "Worker stopped before message completed"
        with self._lock:
            for result in self._pending_results:
                result.mark_failed(error)
            self._pending_results.clear()
        return False, error

    def __del__(self):
        """析构函数"""
        if hasattr(self, "_stop_flag") and not self._stop_flag.is_set():
            self.stop()

    # ===== 抽象方法：由子类实现 =====

    @abstractmethod
    def should_skip_segmentation(self, msg_type: str) -> bool:
        """
        是否跳过分段

        某些消息类型（如图片）不需要分段。

        Args:
            msg_type: 消息类型

        Returns:
            bool: True 表示跳过分段
        """
        pass

    @abstractmethod
    def should_skip_moderation(self, msg_type: str) -> bool:
        """
        是否跳过审核

        某些消息类型（如图片）不需要内容审核。

        Args:
            msg_type: 消息类型

        Returns:
            bool: True 表示跳过审核
        """
        pass

    @abstractmethod
    def _post_send_hook(self, message: Message, used_webhooks: Set[str]) -> bool:
        """
        发送后钩子（平台特定处理）

        例如：企微的 @all workaround

        Args:
            message: 消息对象
            used_webhooks: 使用过的 webhook URL 集合

        Returns:
            bool: True 表示成功，False 表示失败
        """
        pass


__all__ = ["WebhookPoolBase", "AllWebhooksUnavailableError"]
