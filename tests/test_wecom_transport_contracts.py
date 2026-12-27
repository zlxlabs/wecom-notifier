import json
import subprocess
import sys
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


@pytest.mark.parametrize("failure", ["dead-before-reuse", "broken-pipe", "replacement-eof"])
def test_send_recovers_killed_idle_worker(monkeypatch, webhook, worker_probe, worker_processes, failure):
    url, host, path, received = webhook
    after_poll = failure != "dead-before-reuse"
    replacement_exits = failure == "replacement-eof"
    target = url
    if replacement_exits:
        worker_probe("exit-always")
        monkeypatch.setenv("no_proxy", "localhost,failover.localhost")
        target = url.replace("localhost", "failover.localhost")
    sender = Sender(RetryConfig(max_retries=2, retry_delay=0), timeout=5)
    logs = []
    sink = logger.add(logs.append, format="{message}", level="WARNING")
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
        expected = (False, "Unexpected error (EOFError)") if replacement_exits else (True, None)
        assert sender.send_text(target, "recovered") == expected
        _, new = worker_processes
        assert new.pid != old.pid and new.poll() == (7 if replacement_exits else None)
        assert old.stdin.closed and old.stdout.closed
        assert old.stdin.write.call_count == (2 if after_poll else 1)
        assert new.stdin.write.call_count == 1
        reason = "BrokenPipeError" if after_poll else "exited"
        assert sum(f"WORKER-REUSE-RECOVER ({reason})" in message for message in logs) == 1
        assert received == [
            (host, path, {"msgtype": "text", "text": {"content": text}})
            for text in (["warm"] if replacement_exits else ["warm", "recovered"])
        ]
    finally:
        logger.remove(sink)
        sender.close()


@pytest.mark.parametrize("after_post", [False, True], ids=["before-post", "after-post"])
def test_reused_worker_eof_after_stdin_is_not_retried(
    monkeypatch, webhook, worker_probe, worker_processes, after_post,
):
    url, host, path, received = webhook
    worker_probe("exit-after-post" if after_post else "exit-on-reuse")
    monkeypatch.setenv("no_proxy", "localhost,failover.localhost")
    failover_url = url.replace("localhost", "failover.localhost")
    sender = Sender(RetryConfig(max_retries=2, retry_delay=0), timeout=5)
    logs = []
    sink = logger.add(logs.append, format="{message}", level="WARNING")
    try:
        assert sender.send_text(url, "warm") == (True, None)
        result = sender.send_text(failover_url, "do not replay")
        data = {"msgtype": "text", "text": {"content": "do not replay"}}
        assert received == [(host, path, {"msgtype": "text", "text": {"content": "warm"}})] + (
            [(host.replace("localhost", "failover.localhost"), path, data)] if after_post else []
        )
        assert result == (False, "Unexpected error (EOFError)")
        [old] = worker_processes
        assert old.returncode == 7 and old.stdin.closed and old.stdout.closed
        assert old.stdin.write.call_count == 2
        args, _ = old.stdin.write.call_args
        assert json.loads(args[0])[:2] == [failover_url, data]
        assert not any("WORKER-REUSE-RECOVER" in message for message in logs)
    finally:
        logger.remove(sink)
        sender.close()


def test_idle_worker_survives_caller_process_group_sigint(webhook, worker_probe):
    url, host, path, received = webhook
    marker = worker_probe(None)
    script = f'''
import os, signal
from pathlib import Path
from wecom_notifier.platforms.wecom.sender import RetryConfig, Sender

signals = []
signal.signal(signal.SIGINT, lambda sig, frame: signals.append(sig))
sender = Sender(RetryConfig(max_retries=0), timeout=5)
try:
    assert sender.send_text({url!r}, "warm") == (True, None)
    _, pid, _ = Path({str(marker)!r}).read_text().split()
    group = os.getpgrp()
    assert group == os.getpid(), "signal test must run in its own process group"
    os.killpg(group, signal.SIGINT)
    assert sender.send_text({url!r}, "after SIGINT") == (True, None)
    assert signals == [signal.SIGINT]
    assert os.getpgid(int(pid)) != group, "HTTP worker stayed in the caller's group"
finally:
    sender.close()
'''
    # 仅测试调用方使用独立会话，避免向 pytest 或宿主发送组信号。
    run = subprocess.run(
        [sys.executable, "-c", script], start_new_session=True, capture_output=True, text=True, timeout=12,
    )
    assert run.returncode == 0, run.stderr
    warm, after_signal = marker.read_text().splitlines()
    assert warm == after_signal  # 同一个 worker 必须继续发送，不能靠恢复路径掩盖未隔离。
    assert received == [
        (host, path, {"msgtype": "text", "text": {"content": text}})
        for text in ("warm", "after SIGINT")
    ]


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
