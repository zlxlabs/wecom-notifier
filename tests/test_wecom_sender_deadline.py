import ctypes
import functools
import gc
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

from wecom_notifier.platforms.wecom.notifier import WeComNotifier
from wecom_notifier.platforms.wecom.sender import RetryConfig, Sender


@pytest.fixture
def webhook(monkeypatch, request, tmp_path):
    monkeypatch.setenv("no_proxy", "localhost")
    received = []
    variant = getattr(request, "param", "http")
    scheme = "https" if variant == "https" else "http"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.headers["Host"], self.path, json.loads(body)))
            response = b'{"errcode": 0}'
            if variant == "rate-limited" and self.path == "/other" and len(received) == 1:
                response = b'{"errcode": 45009}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        if scheme == "https":
            cert = tmp_path / "loopback.pem"
            key = tmp_path / "loopback.key"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                 "-keyout", str(key), "-out", str(cert)],
                check=True, capture_output=True, timeout=10,
            )
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(
            target=functools.partial(server.serve_forever, poll_interval=0.02), daemon=True,
        )
        thread.start()
        host = f"localhost:{server.server_port}"
        path = "/webhook?key=local-fake"
        try:
            yield f"{scheme}://{host}{path}", host, path, received
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def worker_probe(monkeypatch, tmp_path):
    """在实际 -m 子进程中打桩，不替换 Sender 的启动或管道。"""
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, (
        str(tmp_path), str(repo_root), os.getenv("PYTHONPATH"),
    ))))

    def install(stall):
        marker = tmp_path / "events"
        (tmp_path / "sitecustomize.py").write_text(f'''
import ctypes, json, os, socket, sys, threading, time
from pathlib import Path
from urllib.parse import urlsplit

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

    if mode in ("buffered", "buffered-by-path", "startup"):
        release = marker.with_name("release")
        if mode.startswith("buffered"):
            payload = json.loads(sys.stdin.buffer.peek())
            if mode == "buffered-by-path":
                release = marker.with_name("release-" + urlsplit(payload[0]).path.lstrip("/"))
            record("buffered", json.dumps(payload))
        else:
            record("before_recv", "-")
        while not release.exists():
            time.sleep(0.02)

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        record("entered_dns", host)
        if first and mode == "dns":
            threading.Event().wait()
        if first and mode == "c_dns":
            ctypes.CDLL(None).pause()  # 模拟释放 GIL 后阻塞在 libc 的解析调用
        if first and mode == "exit":
            os._exit(7)
        if host == "failover.localhost" and (mode == "exit-always" or (first and mode == "exit-on-reuse")):
            os._exit(7)
        return real_getaddrinfo("127.0.0.1", port, *args, **kwargs)

    socket.getaddrinfo = getaddrinfo

    if mode == "exit-after-post":
        import requests

        real_post = requests.post

        def post(url, *args, **kwargs):
            response = real_post(url, *args, **kwargs)
            if first and urlsplit(url).hostname == "failover.localhost":
                os._exit(7)  # HTTP 服务端已响应，向父进程写 stdout 回执前退出。
            return response

        requests.post = post
''')
        return marker

    return install


@pytest.fixture
def worker_processes(monkeypatch):
    processes = []
    popen = subprocess.Popen

    def start(*args, **kwargs):
        process = popen(*args, **kwargs)
        process.stdin.write = Mock(wraps=process.stdin.write)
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


def _wire_environments(process):
    return [json.loads(args[0])[3] for args, _ in process.stdin.write.call_args_list]


@pytest.mark.skipif(shutil.which("openssl") is None, reason="requires openssl for a loopback certificate")
@pytest.mark.parametrize("webhook", ["https"], indirect=True)
def test_reused_sender_revokes_and_restores_ca(monkeypatch, tmp_path, webhook, worker_processes):
    url, host, path, received = webhook
    key = "REQUESTS_CA_BUNDLE"
    cert = str(tmp_path / "loopback.pem")
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
    monkeypatch.setenv(key, cert)
    sender = Sender(RetryConfig(max_retries=0), timeout=5)
    try:
        assert sender.send_text(url, "trusted") == (True, None)
        monkeypatch.delenv(key)
        assert sender.send_text(url, "untrusted") == (False, "Connection failed")
        assert len(received) == 1  # TLS 认证失败，服务端没有看到第二次 POST。
        monkeypatch.setenv(key, cert)
        assert sender.send_text(url, "trusted again") == (True, None)
        [process] = worker_processes
        assert process.poll() is None
        initial, revoked, restored = _wire_environments(process)
        assert initial[key] == restored[key] == cert and key not in revoked
        assert received == [
            (host, path, {"msgtype": "text", "text": {"content": text}})
            for text in ("trusted", "trusted again")
        ]
    finally:
        sender.close()


def test_reused_sender_adds_and_removes_http_proxy(monkeypatch, webhook, worker_processes):
    url, host, path, received = webhook
    for name in list(os.environ):
        if name.lower() in ("http_proxy", "all_proxy", "no_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("no_proxy", "not-localhost.invalid")
    sender = Sender(RetryConfig(max_retries=0), timeout=5)
    try:
        assert sender.send_text(url, "direct") == (True, None)
        proxy = f"http://{host}"
        monkeypatch.setenv("http_proxy", proxy)
        assert sender.send_text(url, "proxied") == (True, None)
        monkeypatch.delenv("http_proxy")
        assert sender.send_text(url, "direct again") == (True, None)
        [process] = worker_processes
        assert process.poll() is None
        initial, proxied, removed = _wire_environments(process)
        proxy_key = "HTTP_PROXY" if os.name == "nt" else "http_proxy"
        assert proxy_key not in initial and proxied[proxy_key] == proxy and proxy_key not in removed
        # 代理请求使用 absolute-form；直接请求使用 origin-form。
        assert received == [
            (host, target, {"msgtype": "text", "text": {"content": text}})
            for target, text in ((path, "direct"), (url, "proxied"), (path, "direct again"))
        ]
    finally:
        sender.close()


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


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX child exit status")
def test_stop_timeout_reaps_all_buffered_workers_before_release(webhook, worker_probe, worker_processes):
    marker = worker_probe("buffered")
    url, _, _, received = webhook
    targets = [url, url + "-pool"]
    notifier = WeComNotifier(max_retries=0)
    notifier.sender.timeout = 30  # 停机先超时，而不是 HTTP 截止时间先到。
    try:
        single = notifier.send_text(targets[0], "single")
        pooled = notifier.send_text([targets[1]], "pool")

        def buffered_events():
            text = marker.read_text() if marker.exists() else ""
            return text.splitlines() if text.endswith("\n") and text.count("\n") >= 2 else None

        events = _wait_for(buffered_events)
        expected = dict(zip(targets, ("single", "pool")))
        assert len(events) == 2 and len(worker_processes) == 2
        for event in events:
            stage, pid, wire = event.split(maxsplit=2)
            target, data, timeout, environment = json.loads(wire)
            assert stage == "buffered" and int(pid) in {proc.pid for proc in worker_processes}
            assert data == {"msgtype": "text", "text": {"content": expected.pop(target)}}
            assert timeout == 30 and environment["no_proxy"] == "localhost"
        assert received == [] and not single.wait(0) and not pooled.wait(0)
        outcome = notifier.stop_all()
        reaped_before_release = [proc.returncode for proc in worker_processes]
    finally:
        marker.with_name("release").touch()
        notifier.stop_all()
    manager = next(iter(notifier.webhook_managers.values()))
    pool = next(iter(notifier.webhook_pools.values()))
    for thread in (manager.worker_thread, pool.scheduler_thread):
        thread.join(timeout=3)
        assert not thread.is_alive()
    assert received == []
    assert reaped_before_release == [-signal.SIGKILL, -signal.SIGKILL]
    assert outcome == (False, "Worker stopped before message completed")
    assert single.wait(0) and not single.is_success() and single.error == outcome[1]
    assert pooled.wait(0) and not pooled.is_success() and pooled.error


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX child exit status")
@pytest.mark.parametrize("webhook", ["rate-limited"], indirect=True)
def test_stop_timeout_reaps_only_slow_queue_while_other_drains(
    monkeypatch, webhook, worker_probe, worker_processes,
):
    marker = worker_probe("buffered-by-path")
    url, host, _, received = webhook
    slow_url, other_url = [f"{url.rsplit('/', 1)[0]}/{path}" for path in ("slow", "other")]
    release_slow = marker.with_name("release-slow")
    release_other = marker.with_name("release-other")
    monkeypatch.setattr("wecom_notifier.platforms.wecom.sender.RATE_LIMIT_WAIT_TIME", 0.01)
    notifier = WeComNotifier(max_retries=0)
    notifier.sender.timeout = 30
    slow_payload = {"msgtype": "text", "text": {"content": "slow"}}
    other_payload = {"msgtype": "text", "text": {"content": "other"}}
    at_other_stop = []
    try:
        slow = notifier.send_text(slow_url, "slow")
        other = notifier.send_text([other_url], "other")

        def buffered_events():
            text = marker.read_text() if marker.exists() else ""
            return text.splitlines() if text.endswith("\n") and text.count("\n") >= 2 else None

        expected = {slow_url: slow_payload, other_url: other_payload}
        by_url = {}
        for event in _wait_for(buffered_events):
            stage, pid, wire = event.split(maxsplit=2)
            target, payload, timeout, environment = json.loads(wire)
            assert stage == "buffered" and payload == expected.pop(target)
            assert timeout == 30 and environment["no_proxy"] == "localhost"
            by_url[target] = int(pid)
        by_pid = {proc.pid: proc for proc in worker_processes}
        slow_process, other_process = (by_pid[by_url[target]] for target in (slow_url, other_url))
        assert not expected and len(by_pid) == 2
        assert slow_process is not other_process
        assert received == [] and not slow.wait(0) and not other.wait(0)

        pool = next(iter(notifier.webhook_pools.values()))
        stop_pool = pool.stop

        def stop_and_release_other():
            # 首个队列已超时回收；让另一个队列在收到自己的停机信号前验证 45009 恢复。
            at_other_stop.append((slow_process.returncode, other_process.returncode))
            release_other.touch()
            assert other.wait(2) and other.is_success()
            return stop_pool()

        with monkeypatch.context() as patch:
            patch.setattr(pool, "stop", stop_and_release_other)
            outcome = notifier.stop_all()
        assert at_other_stop == [(-signal.SIGKILL, None)]
        assert slow_process.stdin.closed and slow_process.stdout.closed
        assert outcome == (False, "Worker stopped before message completed")
        assert slow.wait(0) and not slow.is_success() and slow.error == outcome[1]
        assert other.wait(0) and other.is_success()
        assert other_process.returncode is not None  # 所有队列等待结束后统一关闭。
    finally:
        release_other.touch()
        release_slow.touch()
        notifier.stop_all()
    # /slow 放行后仍是 0 次 POST；/other 实收频控响应后成功重试。
    assert received == [(host, "/other", other_payload)] * 2


def test_abort_scope_reaps_buffered_worker(webhook, worker_probe, worker_processes):
    url, _, _, received = webhook
    marker = worker_probe("buffered")
    sender = Sender(RetryConfig(max_retries=0), timeout=30)
    abort = threading.Event()
    reply = []

    def send():
        with sender.abort_scope(abort.is_set):
            reply.append(sender.send_text(url, "cancelled"))

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    try:
        stage, pid, wire = _wait_for(lambda: marker.exists() and marker.read_text()).split(maxsplit=2)
        [process] = worker_processes
        assert (stage, int(pid)) == ("buffered", process.pid)
        assert json.loads(wire)[:2] == [url, {"msgtype": "text", "text": {"content": "cancelled"}}]
        abort.set()
        thread.join(timeout=3)
        assert reply == [(False, "Aborted after stop timeout")]
        assert process.returncode is not None and process.stdin.closed and process.stdout.closed
    finally:
        marker.with_name("release").touch()
        sender.close()
        thread.join(timeout=3)
    assert received == []


@pytest.mark.skipif(not getattr(subprocess, "_USE_POSIX_SPAWN", False), reason="requires posix_spawn")
def test_send_uses_spawn_despite_blocking_at_fork_hook(tmp_path, webhook, worker_probe):
    url, host, path, received = webhook
    marker = worker_probe(None)
    script = tmp_path / "at_fork.py"
    forked = tmp_path / "forked"
    script.write_text(f'''
import os, signal, threading
from pathlib import Path
from wecom_notifier.platforms.wecom.sender import RetryConfig, Sender

spawned = []
real_spawn = os.posix_spawn

def spawn(*args, **kwargs):
    pid = real_spawn(*args, **kwargs)
    spawned.append(pid)
    return pid

def block_in_fork():
    signal.alarm(8)  # 回归时也不留下永久孤儿。
    Path({str(forked)!r}).write_text(str(os.getpid()))
    threading.Event().wait()

os.posix_spawn = spawn
os.register_at_fork(after_in_child=block_in_fork)
sender = Sender(RetryConfig(max_retries=0), timeout=3)
assert sender.send_text({url!r}, "spawned") == (True, None)
[pid] = spawned
assert os.getsid(pid) == os.getpgid(pid) == pid, "HTTP worker did not leave the caller's session"
sender.close()
try:
    os.waitpid(pid, os.WNOHANG)
except ChildProcessError:
    print(pid, flush=True)
else:
    raise AssertionError("HTTP worker was not reaped by Sender.close()")
''')
    run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=6)
    assert run.returncode == 0, run.stderr
    assert not forked.exists()
    assert marker.read_text().split() == ["entered_dns", run.stdout.strip(), "localhost"]
    assert received == [(host, path, {"msgtype": "text", "text": {"content": "spawned"}})]


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux prctl and /proc")
@pytest.mark.parametrize("stall, expected", [
    ("c_dns", ("entered_dns", "localhost")),
    ("startup", ("before_recv", "-")),
], ids=["dns", "interpreter-startup"])
def test_worker_dies_with_sigterm_parent(tmp_path, webhook, worker_probe, stall, expected):
    url, _, _, received = webhook
    marker = worker_probe(stall)
    script = tmp_path / "blocked.py"
    script.write_text(f'''
from wecom_notifier.platforms.wecom.sender import Sender

Sender(timeout=60).send_text({url!r}, "blocked worker")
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
                assert (stage, hostname) == expected
                assert worker_pid != parent.pid and parent.poll() is None
                # 保留写端，防止 stdin EOF 把缺失的 Linux 父死信号掩盖掉。
                writer = os.open(f"/proc/{worker_pid}/fd/0", os.O_WRONLY | os.O_NONBLOCK)
                parent.send_signal(signal.SIGTERM)
                assert parent.wait(timeout=5) == -signal.SIGTERM
                # Python 启动后才能设置 prctl；放行 sitecustomize，验证该窗口的父 PID 校验。
                if stall == "startup":
                    marker.with_name("release").touch()

                def reaped():
                    pid, exit_status = os.waitpid(worker_pid, os.WNOHANG)
                    return (pid, exit_status) if pid else None

                _, status = _wait_for(reaped)
                if stall == "startup":
                    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 1
                else:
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
            payload = [url, {"msgtype": "text"}, 60, {"no_proxy": "localhost"}]
            process.stdin.write(json.dumps(payload).encode("ascii") + b"\n")
            process.stdin.flush()
            event = _wait_for(lambda: marker.exists() and marker.read_text())
            assert event.split() == ["entered_dns", str(process.pid), "localhost"]
            process.stdin.close()
            assert process.wait(timeout=5) == 1
            assert process.stdout.read() == b"" and received == []
        finally:
            if process.returncode is None:
                process.kill()
