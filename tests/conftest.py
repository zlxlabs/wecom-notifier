import queue
import types

import pytest
import requests

from wecom_notifier.platforms.feishu import notifier as feishu_notifier
from wecom_notifier.platforms.wecom import sender


class _FastQueue(queue.Queue):
    """限制阻塞 get() 超时上限为 0.01s，用于绕过飞书空队列停机等待（#36）。"""

    def get(self, block=True, timeout=None):
        if block and timeout is not None and timeout > 0.01:
            timeout = 0.01
        return super().get(block=block, timeout=timeout)


@pytest.fixture(scope="function")
def fast_feishu_stop(monkeypatch):
    """临时绕过 #36（飞书空队列停机 1.0s 等待）的显式 opt-in 夹具；#36 修复后移除。

    仅替换 wecom_notifier.platforms.feishu.notifier.queue 模块绑定，
    不修改 stdlib queue 模块，保留真实 queue.Queue 子类行为与原始 queue.Empty。
    """
    monkeypatch.setattr(
        feishu_notifier,
        "queue",
        types.SimpleNamespace(Queue=_FastQueue, Empty=queue.Empty),
    )


@pytest.fixture
def inline_wecom_http(monkeypatch):
    """让现有请求构造/队列测试的父进程 HTTP 桩可用；进程测试不使用此 fixture。"""
    def post_once(_sender, url, data):
        return sender._post(requests.post, url, data, _sender.timeout)

    monkeypatch.setattr(sender.Sender, "_post_once", post_once, raising=False)
