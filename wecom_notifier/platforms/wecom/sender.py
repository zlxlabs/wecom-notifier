"""
企业微信 HTTP 发送器
"""
import base64
import hashlib
import json
import os
import re
import site
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager
from queue import Queue
from types import SimpleNamespace
from typing import Callable, Dict, Any, Tuple, Optional
import requests

from wecom_notifier.core.logger import get_logger
from wecom_notifier.core.webhook_identity import webhook_identity
from .exceptions import (
    NetworkError,
    WebhookInvalidError,
    RateLimitError,
    WeComError,
    InvalidParameterError
)
from .constants import (
    DEFAULT_TIMEOUT,
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_DELAY,
    DEFAULT_BACKOFF_FACTOR,
    ERRCODE_SUCCESS,
    ERRCODE_WEBHOOK_INVALID,
    ERRCODE_RATE_LIMIT,
    RATE_LIMIT_MAX_RETRIES,
    RATE_LIMIT_WAIT_TIME,
    MSG_TYPE_TEXT,
    MSG_TYPE_MARKDOWN_V2,
    MSG_TYPE_IMAGE
)


def _http_environment():
    """只传递 HTTP 信任与代理设置；保留代理键的大小写和空值。"""
    snapshot = {}
    for name in os.environ:
        if name in (
            "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUEST_METHOD",
        ) or name.lower() in ("http_proxy", "https_proxy", "no_proxy", "all_proxy"):
            value = os.environ.get(name)
            if value is not None:
                snapshot[name] = value
    return snapshot


def _worker_environment():
    """源码树可能只通过父进程的 sys.path 可见；默认安装目录则不要压过标准库。"""
    env = os.environ.copy()
    # Resolve the parent directory of wecom_notifier/ from this module path.
    parent = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    normalized = os.path.normcase(os.path.realpath(parent))
    if any(
        os.path.normcase(os.path.realpath(path)) == normalized
        for path in [*site.getsitepackages(), site.getusersitepackages()]
    ):
        return env
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = parent + os.pathsep + existing if existing else parent
    return env


def _worker_stderr_last_line(stderr_file):
    """只诊断最后一个完整的非空行；任意异常消息都可能含有 webhook。"""
    if stderr_file is None:
        return ""
    try:
        size = stderr_file.seek(0, os.SEEK_END)
        start = max(0, size - 4096)
        stderr_file.seek(start)
        tail = stderr_file.read(4096)
    except OSError:
        return "<stderr read failed>"
    if start:
        _, _, tail = tail.partition(b"\n")  # 丢弃可能被截断的首行。
    line = tail.rstrip().rsplit(b"\n", 1)[-1].strip().decode("utf-8", "replace")
    if re.fullmatch(r"(?:ModuleNotFoundError|ImportError): No module named '[\w.]+'", line):
        return line
    kind, _, _ = line.partition(":")
    if re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", kind):
        return kind
    return "<stderr detail omitted>" if line else ""


def _post(post, url, data, timeout):
    """只回传 HTTP 状态、业务码或脱敏的异常类型，不回传响应体和 URL。"""
    try:
        response = post(url, json=data, timeout=timeout, headers={"Content-Type": "application/json"})
        status = response.status_code
        code = response.json().get('errcode') if 200 <= status < 300 else None
        return status, code if type(code) in (int, float, bool) else None, None
    except requests.Timeout:
        return None, None, "timeout"
    except requests.ConnectionError:
        return None, None, "connection"
    except Exception as error:
        return None, None, type(error).__name__


class _HTTPWorker:
    """监控线程独占启动、管道和回收；调用线程只限时等待结果。"""

    def __init__(self):
        self._jobs = Queue()
        self._lock = threading.Lock()
        self._process = None
        self.closed = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def exchange(self, deadline, should_abort, url, data, timeout):
        # Sender 已登记当前 worker；检查后若发生停机，停机方仍能找到它。
        if should_abort is not None and should_abort():
            return None, None, "aborted"
        result = Future()
        payload = (url, data, timeout, _http_environment())
        with self._lock:
            if self.closed:
                return None, None, "aborted"
            self._jobs.put((result, deadline, payload))
        while True:
            if should_abort is not None and should_abort():
                return None, None, "aborted"
            remaining = deadline - time.monotonic()
            # deadline 只限制等待；已完成的 HTTP 回复不能因调度越线而误报超时并重发（#46）。
            if result.done():
                return result.result()
            if remaining <= 0:
                raise requests.Timeout()
            # 有停机谓词时，不能等到 HTTP 截止时间才发现发送已被取消。
            try:
                return result.result(timeout=remaining if should_abort is None else min(0.05, remaining))
            except FutureTimeout:
                continue

    def is_alive(self):
        """交换空闲进程前检查实际的子进程，而不是监控线程。"""
        with self._lock:
            return not self.closed and self._process is not None and self._process.poll() is None

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
            if self._process is not None:
                self._process.kill()
            self._jobs.put(None)

    def close_and_join(self):
        self.close()
        self.thread.join()

    def _run(self):
        job = self._jobs.get()
        if job is None:
            return
        result = job[0]
        stdin_broken_pipe = False
        stderr_file = None
        try:
            try:
                stderr_file = tempfile.TemporaryFile()
            except OSError:
                get_logger().warning("WORKER-STDERR-DEVNULL: temporary file unavailable")
            with subprocess.Popen(
                [sys.executable, "-m", "wecom_notifier.platforms.wecom._http_worker", str(os.getpid())],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=stderr_file if stderr_file is not None else subprocess.DEVNULL,
                env=_worker_environment(),
                # 较早的 POSIX CPython 仅在 close_fds=False 时支持此快速路径。
                close_fds=os.name != "posix" or hasattr(os, "POSIX_SPAWN_CLOSEFROM"),
            ) as process:
                try:
                    with self._lock:
                        if self.closed:
                            process.kill()
                            result.set_result((None, None, "aborted"))
                            return
                        self._process = process
                    while job is not None:
                        result, deadline, payload = job
                        del job
                        if time.monotonic() >= deadline:
                            raise requests.Timeout()
                        wire = json.dumps(payload).encode("ascii") + b"\n"
                        try:
                            process.stdin.write(wire)
                            process.stdin.flush()
                        except BrokenPipeError:
                            stdin_broken_pipe = True
                            raise
                        del wire
                        line = process.stdout.readline()
                        if not line:
                            raise EOFError("HTTP worker exited without a reply")
                        reply = json.loads(line)
                        del payload
                        result.set_result(reply)
                        job = self._jobs.get()
                finally:
                    # 先终止，再由 Popen 关闭两端管道并 wait；失败路径也不能等空闲子进程自行退出。
                    self.close()
        except Exception as error:
            if result.done():
                raise
            if stdin_broken_pipe and isinstance(error, BrokenPipeError):
                # Popen 清理时可能再次抛出断管；仅标记原先发生在写入/flush 的断管。
                result.set_result((None, None, "stdin-broken-pipe"))
            else:
                if isinstance(error, EOFError):
                    # Popen 已回收子进程；由调用线程输出脱敏诊断，不在监控线程调用错误日志 sink。
                    error.worker_stderr = _worker_stderr_last_line(stderr_file)
                # 不保留含管道和消息缓冲区的 traceback。
                result.set_exception(error.with_traceback(None))
        finally:
            self.close()
            if stderr_file is not None:
                stderr_file.close()


class RetryConfig:
    """重试配置"""

    def __init__(
            self,
            max_retries: int = DEFAULT_MAX_RETRIES,
            retry_delay: float = DEFAULT_RETRY_DELAY,
            backoff_factor: float = DEFAULT_BACKOFF_FACTOR
    ):
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.backoff_factor = backoff_factor


class Sender:
    """企业微信 HTTP 发送器"""

    def __init__(
            self,
            retry_config: Optional[RetryConfig] = None,
            timeout: int = DEFAULT_TIMEOUT
    ):
        """
        初始化发送器

        Args:
            retry_config: 重试配置
            timeout: 单次 HTTP 尝试的总时限（秒），同时用作连接和读取超时
        """
        self.logger = get_logger()
        self.retry_config = retry_config or RetryConfig()
        self.timeout = timeout
        self._abort_local = threading.local()
        self._http_lock = threading.Lock()
        self._idle_worker = None
        self._workers: Dict[_HTTPWorker, Optional[threading.Thread]] = {}
        self._closed = False

    def reap_worker(self, owner: threading.Thread):
        """在队列发布停机失败后，仅终止并回收该队列的在途 HTTP 进程。"""
        with self._http_lock:
            worker = next((worker for worker, thread in self._workers.items() if thread is owner), None)
            if worker is None:
                return
            # 与归还空闲缓存串行，避免把已被终止的进程交给其他队列。
            worker.close()
        worker.thread.join()

    def close(self):
        """不再接受发送，终止并回收所有空闲、启动中和在途的进程。"""
        with self._http_lock:
            self._closed = True
            workers = tuple(self._workers)
            idle, self._idle_worker = self._idle_worker, None
            if idle is not None:
                idle[1].detach()
        for worker in workers:
            worker.close()
        for worker in workers:
            worker.thread.join()
        with self._http_lock:
            for worker in workers:
                self._workers.pop(worker, None)

    def _post_once(self, url, data):
        timeout = self.timeout
        deadline = time.monotonic() + timeout
        check = self._should_abort if getattr(self._abort_local, "should_abort", None) is not None else None
        allow_reuse = True
        while True:
            with self._http_lock:
                if self._closed:
                    return None, None, "aborted"
                idle = None
                if allow_reuse:
                    idle, self._idle_worker = self._idle_worker, None
                # 只缓存一个空闲进程；并发发送不等待卡在 DNS 的其它请求。
                if idle is None:
                    worker = _HTTPWorker()
                else:
                    worker, cleanup = idle
                    cleanup.detach()
                self._workers[worker] = threading.current_thread()
            reusable = False
            try:
                if idle is not None and not worker.is_alive():
                    reason = "exited"
                else:
                    reply = worker.exchange(deadline, check, url, data, timeout)
                    if reply[2] != "stdin-broken-pipe":
                        reusable = reply[2] != "aborted"
                        return reply
                    if idle is None:
                        return None, None, "BrokenPipeError"
                    reason = "BrokenPipeError"
            finally:
                with self._http_lock:
                    if reusable and not self._closed and not worker.closed and self._idle_worker is None:
                        self._idle_worker = (worker, weakref.finalize(self, worker.close_and_join))
                        self._workers[worker] = None  # 空闲进程不再属于上一个队列。
                        worker = None
                if worker is not None:
                    worker.close_and_join()
                    with self._http_lock:
                        self._workers.pop(worker, None)
            # 仅在旧进程未收到完整请求时恢复；若已写完而等不到回执，不确定远端是否已处理。
            allow_reuse = False
            self.logger.warning(f"WORKER-REUSE-RECOVER ({reason}) for webhook_id={webhook_identity(url)}")

    def _unexpected_error(self, error_type, webhook_url):
        error = WeComError(f"Unexpected error ({error_type})")
        self.logger.error(f"{error} for webhook_id={webhook_identity(webhook_url)}")
        return False, str(error)

    @contextmanager
    def abort_scope(self, should_abort: Optional[Callable[[], bool]]):
        """在当前线程绑定停机终态谓词；离开作用域后恢复上一层。"""
        previous = getattr(self._abort_local, "should_abort", None)
        self._abort_local.should_abort = should_abort
        try:
            yield
        finally:
            self._abort_local.should_abort = previous

    @contextmanager
    def _delivery_scope(self, rate_limiter, wait_for_result=None):
        """队列绑定共享限流器；池不传等待回调，由池接管 45009 重试。"""
        previous = getattr(self._abort_local, "delivery", None)
        delivery = SimpleNamespace(limiter=rate_limiter, wait_for_result=wait_for_result, failure_kind=None)
        self._abort_local.delivery = delivery
        try:
            yield delivery
        finally:
            self._abort_local.delivery = previous

    def _should_abort(self) -> bool:
        should_abort = getattr(self._abort_local, "should_abort", None)
        return self._closed or bool(should_abort and should_abort())

    def send_text(
            self,
            webhook_url: str,
            content: str,
            mentioned_list: Optional[list] = None,
            mentioned_mobile_list: Optional[list] = None
    ) -> Tuple[bool, Optional[str]]:
        """
        发送文本消息

        Args:
            webhook_url: Webhook地址
            content: 文本内容
            mentioned_list: @的用户列表
            mentioned_mobile_list: @的手机号列表

        Returns:
            Tuple[bool, Optional[str]]: (是否成功, 错误信息)
        """
        data = {
            "msgtype": MSG_TYPE_TEXT,
            "text": {
                "content": content
            }
        }

        if mentioned_list:
            data["text"]["mentioned_list"] = mentioned_list
        if mentioned_mobile_list:
            data["text"]["mentioned_mobile_list"] = mentioned_mobile_list

        return self._send_request(webhook_url, data)

    def send_markdown(
            self,
            webhook_url: str,
            content: str
    ) -> Tuple[bool, Optional[str]]:
        """
        发送Markdown v2消息

        Args:
            webhook_url: Webhook地址
            content: Markdown内容

        Returns:
            Tuple[bool, Optional[str]]: (是否成功, 错误信息)
        """
        data = {
            "msgtype": MSG_TYPE_MARKDOWN_V2,
            "markdown_v2": {
                "content": content
            }
        }

        return self._send_request(webhook_url, data)

    def send_image(
            self,
            webhook_url: str,
            image_base64: str,
            image_md5: str
    ) -> Tuple[bool, Optional[str]]:
        """
        发送图片消息

        Args:
            webhook_url: Webhook地址
            image_base64: 图片base64编码
            image_md5: 图片MD5值

        Returns:
            Tuple[bool, Optional[str]]: (是否成功, 错误信息)
        """
        data = {
            "msgtype": MSG_TYPE_IMAGE,
            "image": {
                "base64": image_base64,
                "md5": image_md5
            }
        }

        return self._send_request(webhook_url, data)

    def send_mention_all(self, webhook_url: str) -> Tuple[bool, Optional[str]]:
        """
        发送@all消息（用于markdown_v2和image的workaround）

        Args:
            webhook_url: Webhook地址

        Returns:
            Tuple[bool, Optional[str]]: (是否成功, 错误信息)
        """
        return self.send_text(webhook_url, "", mentioned_list=["@all"])

    def _send_request(self, webhook_url: str, data: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        """
        发送HTTP请求（带智能重试）

        重试策略：
        1. 网络错误（超时、连接失败）：指数退避，最多重试3次
        2. 服务端频控（企微返回45009）：等待65秒，最多重试5次
        3. 其他错误（webhook无效等）：立即失败

        Args:
            webhook_url: Webhook地址
            data: 请求数据

        Returns:
            Tuple[bool, Optional[str]]: (是否成功, 错误信息)
        """
        network_retry_count = 0  # 网络错误重试计数
        rate_limit_retry_count = 0  # 频控重试计数
        last_error = None
        delivery = getattr(self._abort_local, "delivery", None)

        while True:
            if delivery is not None:
                delivery.failure_kind = "transient"
            if self._should_abort():
                return False, "Aborted after stop timeout"
            try:
                attempt_desc = f"network_retry={network_retry_count}, rate_limit_retry={rate_limit_retry_count}"
                self.logger.debug(
                    f"Sending request to webhook_id={webhook_identity(webhook_url)} "
                    f"({attempt_desc})"
                )

                # 同步日志 sink 可能阻塞跨过停机超时，发包前重查中止标志。
                if self._should_abort():
                    return False, "Aborted after stop timeout"

                status, errcode, error_type = self._post_once(webhook_url, data)
                if error_type == "aborted" or self._should_abort():
                    return False, "Aborted after stop timeout"
                if error_type == "timeout":
                    raise requests.Timeout()
                if error_type == "connection":
                    raise requests.ConnectionError()
                if error_type is not None:
                    return self._unexpected_error(error_type, webhook_url)
                if not 200 <= status < 300:
                    return False, f"HTTP {status}"

                safe_errcode = errcode if type(errcode) is int else "unknown"

                if errcode == ERRCODE_SUCCESS:
                    self.logger.info(f"Message sent successfully")
                    return True, None

                # 处理不同错误码
                if errcode == ERRCODE_WEBHOOK_INVALID:
                    if delivery is not None:
                        delivery.failure_kind = "webhook"
                    error = WebhookInvalidError(
                        f"Invalid webhook (code {safe_errcode})"
                    )
                    self.logger.error(
                        f"Webhook invalid (code {safe_errcode}) for "
                        f"webhook_id={webhook_identity(webhook_url)}"
                    )
                    return False, str(error)

                elif errcode == ERRCODE_RATE_LIMIT:
                    # 服务端频控：可能是其他程序触发的，需要等待足够长的时间
                    error = RateLimitError(
                        f"Rate limit exceeded (code {safe_errcode})"
                    )
                    self.logger.warning(
                        f"Server-side rate limit exceeded (code {safe_errcode}) for "
                        f"webhook_id={webhook_identity(webhook_url)}"
                    )

                    if delivery is not None:
                        mark = getattr(delivery.limiter, "mark_server_rate_limited", None)
                        if mark is not None:
                            mark(RATE_LIMIT_WAIT_TIME)
                            delivery.failure_kind = "rate_limit"
                        # 旧限流器不能锁定配额：交给池按普通可换址失败处理。
                        if delivery.wait_for_result is None:
                            return False, str(error)

                    if rate_limit_retry_count < RATE_LIMIT_MAX_RETRIES:
                        rate_limit_retry_count += 1
                        if delivery is None:
                            time.sleep(RATE_LIMIT_WAIT_TIME)
                        elif delivery.limiter.acquire(wait_for_result=delivery.wait_for_result) is False:
                            return False, f"{error}; interrupted by stop"
                        if self._should_abort():
                            return False, "Aborted after stop timeout"
                        network_retry_count = 0
                        continue
                    self.logger.error(f"Rate limit retry exhausted ({RATE_LIMIT_MAX_RETRIES} times)")
                    return False, str(error)

                else:
                    # 仅确定由正文触发的错误跳过换址；未知 API 错误仍允许切换。
                    if delivery is not None and type(errcode) is int and errcode in (44002, 44004, 45001, 45002):
                        delivery.failure_kind = "content"
                    error = WeComError(f"API error {safe_errcode}")
                    self.logger.error(
                        f"API error {safe_errcode} for "
                        f"webhook_id={webhook_identity(webhook_url)}"
                    )
                    return False, str(error)

            except Exception as error:
                if self._should_abort():
                    return False, "Aborted after stop timeout"
                if isinstance(error, requests.Timeout):
                    last_error = NetworkError("Request timeout")
                    self.logger.warning(f"Request timeout for webhook_id={webhook_identity(webhook_url)}")
                elif isinstance(error, requests.ConnectionError):
                    last_error = NetworkError("Connection failed")
                    self.logger.warning(f"Connection failed for webhook_id={webhook_identity(webhook_url)}")
                else:
                    detail = getattr(error, "worker_stderr", None)
                    if detail:
                        self.logger.error(
                            "WORKER-STDERR-LASTLINE for webhook_id={}: {}", webhook_identity(webhook_url), detail,
                        )
                    return self._unexpected_error(type(error).__name__, webhook_url)

            # 处理网络错误重试
            if isinstance(last_error, NetworkError):
                if network_retry_count < self.retry_config.max_retries:
                    network_retry_count += 1
                    delay = self.retry_config.retry_delay * (self.retry_config.backoff_factor ** (network_retry_count - 1))
                    self.logger.info(
                        f"Network error, retrying in {delay}s "
                        f"(network_retry {network_retry_count}/{self.retry_config.max_retries})"
                    )
                    time.sleep(delay)
                    if self._should_abort():
                        return False, "Aborted after stop timeout"
                    continue
                else:
                    self.logger.error(f"Network retry exhausted ({self.retry_config.max_retries} times)")
                    return False, str(last_error)

            # 其他未处理的错误
            self.logger.error(f"Unhandled error: {last_error}")
            return False, str(last_error)

    @staticmethod
    def prepare_image(image_path: Optional[str] = None, image_base64: Optional[str] = None) -> Tuple[str, str]:
        """
        准备图片数据（base64和MD5）

        Args:
            image_path: 图片文件路径
            image_base64: 图片base64编码（二选一）

        Returns:
            Tuple[str, str]: (base64编码, MD5值)

        Raises:
            InvalidParameterError: 参数错误
        """
        if image_path:
            with open(image_path, 'rb') as f:
                image_data = f.read()
            image_base64 = base64.b64encode(image_data).decode('utf-8')
        elif image_base64:
            try:
                image_data = base64.b64decode(image_base64)
            except Exception as e:
                raise InvalidParameterError(f"Invalid base64 data: {e}")
        else:
            raise InvalidParameterError("Either image_path or image_base64 must be provided")

        # 计算MD5
        md5 = hashlib.md5(image_data).hexdigest()

        return image_base64, md5


__all__ = ["Sender", "RetryConfig"]
