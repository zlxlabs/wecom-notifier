import json
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from loguru import logger

from test_wecom_sender_deadline import webhook, worker_probe, worker_processes
from wecom_notifier.platforms.wecom import WeComNotifier, sender as transport
from wecom_notifier.platforms.wecom.sender import RetryConfig, Sender


@pytest.mark.parametrize("before_wait", [False, True], ids=["after-result", "before-wait"])
def test_completed_reply_wins_at_deadline(monkeypatch, webhook, worker_processes, before_wait):
    url, host, path, received = webhook
    caller = threading.current_thread()
    futures = []
    offset = 0

    class ObservedFuture(Future):
        def __init__(self):
            super().__init__()
            futures.append(self)

        def result(self, timeout=None):
            nonlocal offset
            reply = super().result(timeout)
            if not before_wait and self is futures[0]:
                offset = 10  # 子进程已回复，但调用线程在 deadline 之后才恢复。
            return reply

    def monotonic():
        nonlocal offset
        if before_wait and threading.current_thread() is caller and not offset and futures:
            # 首次检查等待预算前，真实子进程已完成回复，调用线程却已越过 deadline。
            Future.result(futures[0], timeout=5)
            offset = 10
        return time.monotonic() + offset

    monkeypatch.setattr(transport, "Future", ObservedFuture)
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=monotonic, sleep=time.sleep))
    sender = Sender(RetryConfig(max_retries=1, retry_delay=0), timeout=5)
    data = {"msgtype": "text", "text": {"content": "once"}}
    try:
        assert sender.send_text(url, "once") == (True, None)
        assert offset == 10 and received == [(host, path, data)]
        [process] = worker_processes
        [(args, _)] = process.stdin.write.call_args_list
        assert args[0].endswith(b"\n")
        target, payload, timeout, env = json.loads(args[0])
        assert (target, payload, timeout, env["no_proxy"]) == (url, data, 5, "localhost")
    finally:
        sender.close()


@pytest.mark.parametrize("after_poll", [False, True], ids=["dead-before-reuse", "broken-pipe"])
def test_send_recovers_killed_idle_worker(monkeypatch, webhook, worker_processes, after_poll):
    url, host, path, received = webhook
    sender = Sender(RetryConfig(max_retries=0), timeout=5)
    try:
        assert sender.send_text(url, "warm") == (True, None)
        [old] = worker_processes
        if after_poll:
            poll = old.poll

            def die_after_poll():
                status = poll()
                assert status is None
                monkeypatch.setattr(old, "poll", poll)
                old.kill()
                old.wait(timeout=5)
                return status  # 第一次检查的存活结果已过时，向真实管道写入将失败。

            monkeypatch.setattr(old, "poll", die_after_poll)
        else:
            old.kill()
            old.wait(timeout=5)
        assert sender.send_text(url, "recovered") == (True, None)
        _, new = worker_processes
        assert new.pid != old.pid and new.poll() is None
        assert old.stdin.closed and old.stdout.closed
        assert old.stdin.write.call_count == (2 if after_poll else 1)
        assert received == [
            (host, path, {"msgtype": "text", "text": {"content": text}})
            for text in ("warm", "recovered")
        ]
    finally:
        sender.close()


@pytest.mark.parametrize("replacement_exits", [False, True], ids=["recovered", "fresh-eof"])
def test_reused_worker_eof_only_restarts_once(
    monkeypatch, webhook, worker_probe, worker_processes, replacement_exits,
):
    url, host, path, received = webhook
    worker_probe("exit-always" if replacement_exits else "exit-on-reuse")
    monkeypatch.setenv("no_proxy", "localhost,failover.localhost")
    failover_url = url.replace("localhost", "failover.localhost")
    sender = Sender(RetryConfig(max_retries=2, retry_delay=0), timeout=5)
    logs = []
    sink = logger.add(logs.append, format="{message}", level="WARNING")
    try:
        assert sender.send_text(url, "warm") == (True, None)
        expected = (False, "Unexpected error (EOFError)") if replacement_exits else (True, None)
        assert sender.send_text(failover_url, "recover") == expected
        old, new = worker_processes
        assert old.pid != new.pid and old.returncode is not None
        assert old.stdin.write.call_count == 2 and new.stdin.write.call_count == 1
        assert sum("WORKER-REUSE-RECOVER" in message and "EOFError" in message for message in logs) == 1
        assert received == [(host, path, {"msgtype": "text", "text": {"content": "warm"}})] + (
            [] if replacement_exits else [
                (host.replace("localhost", "failover.localhost"), path,
                 {"msgtype": "text", "text": {"content": "recover"}})
            ]
        )
    finally:
        logger.remove(sink)
        sender.close()


def test_queued_text_keeps_mention_snapshot(webhook, worker_probe):
    url, host, path, received = webhook
    release = worker_probe("buffered").with_name("release")
    users, mobiles = ["original-user"], ["13000000000"]
    with WeComNotifier(max_retries=0) as notifier:
        try:
            blocker = notifier.send_text(url, "first")
            queued = notifier.send_text(url, "queued", mentioned_list=users, mentioned_mobile_list=mobiles)
            assert not blocker.wait(0) and not queued.wait(0) and received == []
            users.clear()
            users.append("other-user")
            mobiles.clear()
            mobiles.append("13100000000")
        finally:
            release.touch()
        assert blocker.wait(5) and blocker.is_success()
        assert queued.wait(5) and queued.is_success()
    assert received == [
        (host, path, {"msgtype": "text", "text": {"content": "first"}}),
        (host, path, {"msgtype": "text", "text": {
            "content": "queued", "mentioned_list": ["original-user"],
            "mentioned_mobile_list": ["13000000000"],
        }}),
    ]
