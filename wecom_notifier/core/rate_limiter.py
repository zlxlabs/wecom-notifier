"""
频率限制器 - 滑动窗口算法
"""
import threading
import time
from collections import deque
from .constants import DEFAULT_RATE_LIMIT, DEFAULT_TIME_WINDOW


class RateLimiter:
    """
    频率限制器，使用滑动窗口算法

    限制在指定时间窗口内的请求数量
    """

    def __init__(self, max_count: int = DEFAULT_RATE_LIMIT, time_window: int = DEFAULT_TIME_WINDOW):
        """
        初始化频率限制器

        Args:
            max_count: 时间窗口内的最大请求数
            time_window: 时间窗口大小（秒）
        """
        self.max_count = max_count
        self.time_window = time_window
        self.timestamps = deque()
        self.lock = threading.Lock()
        self.lockout_until = 0.0  # 单调时钟上的服务端解锁时刻

    def acquire(self, *, wait_for_result=None, blocking=True):
        """获取配额；不等待或消息已终态时返回 False，成功照常返回 None。"""
        while True:
            with self.lock:
                now = time.monotonic()
                delay = self._wait_time_locked(now)
                if delay == 0:
                    self.timestamps.append(now)
                    return

            if not blocking:
                return False
            if wait_for_result is None:
                time.sleep(delay)
            elif wait_for_result(delay):
                return False

    def try_acquire(self) -> bool:
        """原子地尝试占用配额，不等待。"""
        return self.acquire(blocking=False) is not False

    def _clean_expired_timestamps(self, now: float) -> None:
        while self.timestamps and now >= self.timestamps[0] + self.time_window:
            self.timestamps.popleft()

    def _wait_time_locked(self, now: float) -> float:
        self._clean_expired_timestamps(now)
        quota_ready = self.timestamps[0] + self.time_window if len(self.timestamps) >= self.max_count else now
        return max(0.0, max(quota_ready, self.lockout_until) - now)

    def get_wait_time(self) -> float:
        """返回本地配额及服务端锁定都允许发送前的剩余秒数。"""
        with self.lock:
            return self._wait_time_locked(time.monotonic())

    def get_server_lockout_remaining(self) -> float:
        """只查询服务端锁定的剩余秒数，不包含本地配额等待。"""
        with self.lock:
            return max(0.0, self.lockout_until - time.monotonic())

    def get_available_count(self) -> int:
        """返回当前可用的请求配额数量。"""
        with self.lock:
            now = time.monotonic()
            self._clean_expired_timestamps(now)
            return 0 if now < self.lockout_until else self.max_count - len(self.timestamps)

    def get_next_available_time(self) -> float:
        """返回下次可用的 Unix 墙钟时间戳；调度请使用 get_wait_time。"""
        return time.time() + self.get_wait_time()

    def is_available_now(self) -> bool:
        """检查当前是否可发，包含服务端锁定。"""
        return self.get_available_count() > 0

    def mark_server_rate_limited(self, lockout_duration: int = None) -> None:
        """
        标记服务端返回了频控错误，进入锁定期

        在锁定期内，所有 acquire() 调用都会等待，直到锁定期结束。
        这确保了即使其他程序触发了频控，当前程序的消息也能在等待后成功发送。

        Args:
            lockout_duration: 锁定时长（秒），默认使用时间窗口大小
        """
        if lockout_duration is None:
            lockout_duration = self.time_window

        with self.lock:
            self.lockout_until = max(self.lockout_until, time.monotonic() + lockout_duration)

    def reset(self) -> None:
        """重置限制器"""
        with self.lock:
            self.timestamps.clear()
            self.lockout_until = 0.0

    def __repr__(self):
        lockout_remaining = self.get_server_lockout_remaining()
        available = self.get_available_count()
        status = f"LOCKED({lockout_remaining:.1f}s)" if lockout_remaining else "OK"
        return f"<RateLimiter max={self.max_count} window={self.time_window}s available={available} status={status}>"
