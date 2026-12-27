import pytest
import requests

from wecom_notifier.platforms.wecom import sender


@pytest.fixture
def inline_wecom_http(monkeypatch):
    """让现有请求构造/队列测试的父进程 HTTP 桩可用；进程测试不使用此 fixture。"""
    def post_once(_sender, url, data):
        return sender._post(requests.post, url, data, _sender.timeout)

    monkeypatch.setattr(sender.Sender, "_post_once", post_once, raising=False)
