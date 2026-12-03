import ctypes
import gc
import json
import os
import signal
import subprocess
import sys
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from wecom_notifier.platforms.wecom.notifier import WeComNotifier
from wecom_notifier.platforms.wecom.sender import RetryConfig, Sender


@pytest.fixture
def webhook(monkeypatch):
    monkeypatch.setenv("no_proxy", "localhost")
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.headers["Host"], self.path, json.loads(body)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"errcode": 0}')

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host = f"localhost:{server.server_port}"
        path = "/webhook?key=local-fake"
        try:
            yield f"http://{host}{path}", host, path, received
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def worker_probe(monkeypatch, tmp_path):
    """在实际 -m 子进程中打桩，不替换 Sender 的启动或管道。"""
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, (str(tmp_path), os.getenv("PYTHONPATH")))))

    def install(stall):
        marker = tmp_path / "events"
        (tmp_path / "sitecustomize.py").write_text(f'''
import ctypes, os, socket, sys, threading
from pathlib import Path

if sys.argv[0] == "-m":
    marker = Path({str(marker)!r})
    first = not marker.exists()
    mode = {stall!r}

    def record(stage, host):
        with marker.open("a") as events:
            events.write(f"{{stage}} {{os.getpid()}} {{host}}\\n")

    if first and mode == "pipe":
        record("before_recv", "-")
        threading.Event().wait()

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        record("entered_dns", host)
        if first and mode == "dns":
            threading.Event().wait()
        if first and mode == "c_dns":
            ctypes.CDLL(None).pause()  # 模拟释放 GIL 后阻塞在 libc 的解析调用
        if first and mode == "exit":
            os._exit(7)
        return real_getaddrinfo("127.0.0.1", port, *args, **kwargs)

    socket.getaddrinfo = getaddrinfo
''')
        return marker

    return install


@pytest.fixture
def worker_processes(monkeypatch):
    processes = []
    popen = subprocess.Popen

    def start(*args, **kwargs):
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", start)
    yield processes
    for process in processes:
        if process.returncode is None:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("stall", ["dns", "pipe", "exit"])
def test_send_timeout_reaps_worker_and_same_queue_recovers(webhook, worker_probe, worker_processes, stall):
    marker = worker_probe(stall)
    url, host, path, received = webhook
    with WeComNotifier(max_retries=0) as notifier:
        notifier.sender.timeout = 2
        started = time.monotonic()
        if stall == "pipe":
            # 大于管道缓冲区：只限制读响应、不限制写请求的实现会卡住。
            failed = notifier.send_image(url, image_base64="AAAA" * (512 * 1024))
        else:
            failed = notifier.send_text(url, "blocked in DNS")
        assert failed.wait(4) and time.monotonic() - started < 4
        assert not failed.is_success()
        assert ("EOFError" if stall == "exit" else "Request timeout") in failed.error
        stage, first_pid, hostname = marker.read_text().split()
        assert (stage, hostname) == (
            ("before_recv", "-") if stall == "pipe" else ("entered_dns", "localhost")
        )
        assert received == []

        for text in ("recovered", "reused"):
            result = notifier.send_text(url, text)
            assert result.wait(4) and result.is_success()
        _, recovered, reused = marker.read_text().splitlines()
        stage, next_pid, hostname = recovered.split()
        assert (stage, hostname) == ("entered_dns", "localhost")
        assert first_pid != next_pid and reused == recovered
        assert received == [
            (host, path, {"msgtype": "text", "text": {"content": text}})
            for text in ("recovered", "reused")
        ]
    assert [process.pid for process in worker_processes] == [int(first_pid), int(next_pid)]
    assert all(process.returncode is not None for process in worker_processes)


def test_unguarded_script_sends_once_in_separate_worker(tmp_path, webhook, worker_probe):
    url, host, path, received = webhook
    marker = worker_probe(None)
    script = tmp_path / "unguarded.py"
    script.write_text(f'''
import os
from wecom_notifier import WeComNotifier

print(f"caller {{os.getpid()}}", flush=True)
with WeComNotifier(max_retries=0) as notifier:
    result = notifier.send_text({url!r}, "top level", async_send=False)
    assert result.is_success(), result.error
''')
    run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=10)
    assert run.returncode == 0, run.stderr
    [caller] = run.stdout.splitlines()
    tag, caller_pid = caller.split()
    stage, worker_pid, hostname = marker.read_text().split()
    assert tag == "caller" and caller_pid != worker_pid
    assert (stage, hostname) == ("entered_dns", "localhost")
    assert received == [(host, path, {"msgtype": "text", "text": {"content": "top level"}})]


def test_discarded_sender_reaps_idle_worker(webhook, worker_processes):
    url, _, _, _ = webhook
    sender = Sender(RetryConfig(max_retries=0))
    # 谓词在执行阶段可以捕获 Sender，但空闲监控线程不得继续持有它。
    with sender.abort_scope(lambda owner=sender: owner is None):
        assert sender.send_text(url, "before GC") == (True, None)
    [process] = worker_processes
    assert process.poll() is None
    ref = weakref.ref(sender)
    del sender
    gc.collect()
    assert ref() is None
    # 不调用 poll()/wait() 代替 finalizer 回收。
    assert process.returncode is not None
    assert process.stdin.closed and process.stdout.closed


def _wait_for(probe):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(0.02)
    pytest.fail("timed out waiting for worker event")


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux prctl and /proc")
def test_worker_in_dns_dies_with_sigterm_parent(tmp_path, webhook, worker_probe):
    url, _, _, received = webhook
    marker = worker_probe("c_dns")
    script = tmp_path / "blocked.py"
    script.write_text(f'''
from wecom_notifier.platforms.wecom.sender import Sender

Sender(timeout=60).send_text({url!r}, "blocked DNS")
''')
    # 令测试进程接管并回收被杀父进程的子进程，不依赖环境的 PID 1。
    prctl = ctypes.CDLL(None).prctl
    previous = ctypes.c_int()
    assert prctl(37, ctypes.byref(previous), 0, 0, 0) == 0  # PR_GET_CHILD_SUBREAPER
    assert prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
    worker_pid = writer = status = None
    try:
        with subprocess.Popen([sys.executable, str(script)]) as parent:
            try:
                event = _wait_for(lambda: marker.exists() and marker.read_text())
                stage, pid, hostname = event.split()
                worker_pid = int(pid)
                assert (stage, hostname) == ("entered_dns", "localhost")
                assert worker_pid != parent.pid and parent.poll() is None
                # 保留写端，防止 stdin EOF 把缺失的 Linux 父死信号掩盖掉。
                writer = os.open(f"/proc/{worker_pid}/fd/0", os.O_WRONLY | os.O_NONBLOCK)
                parent.send_signal(signal.SIGTERM)
                assert parent.wait(timeout=5) == -signal.SIGTERM
                def reaped():
                    pid, exit_status = os.waitpid(worker_pid, os.WNOHANG)
                    return (pid, exit_status) if pid else None

                _, status = _wait_for(reaped)
                assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
                assert received == []
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)
    finally:
        if writer is not None:
            os.close(writer)
        if worker_pid is not None and status is None:
            os.kill(worker_pid, signal.SIGKILL)
            os.waitpid(worker_pid, 0)
        assert prctl(36, previous.value, 0, 0, 0) == 0


@pytest.mark.skipif(sys.platform != "linux", reason="requires libc pause")
def test_worker_in_dns_exits_on_stdin_eof(webhook, worker_probe):
    url, _, _, received = webhook
    marker = worker_probe("c_dns")
    process = subprocess.Popen(
        [sys.executable, "-m", "wecom_notifier.platforms.wecom._http_worker", str(os.getpid())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    with process:
        try:
            process.stdin.write(json.dumps([url, {"msgtype": "text"}, 60]).encode("ascii") + b"\n")
            process.stdin.flush()
            event = _wait_for(lambda: marker.exists() and marker.read_text())
            assert event.split() == ["entered_dns", str(process.pid), "localhost"]
            process.stdin.close()
            assert process.wait(timeout=5) == 1
            assert process.stdout.read() == b"" and received == []
        finally:
            if process.returncode is None:
                process.kill()
