import functools
import json
import linecache
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from itertools import groupby
from types import SimpleNamespace

from loguru import logger as loguru_logger
import pytest

from wecom_notifier.platforms.wecom import notifier as notifier_module
from wecom_notifier.platforms.wecom import sender as sender_module
from wecom_notifier.platforms.wecom.models import Message


URL = "https://example.invalid/webhook"
STOPPED = "Notifier has been stopped"
STOP_TIMEOUT = "Worker stopped before message completed"


@pytest.fixture(params=["single", "pool"])
def route(request):
    notifier = notifier_module.WeComNotifier(max_retries=0)
    if request.param == "single":
        yield notifier, URL, notifier.webhook_managers, "worker_thread"
    else:
        yield notifier, [URL], notifier.webhook_pools, "scheduler_thread"
    notifier.stop_all()


@pytest.fixture
def transport(monkeypatch, inline_wecom_http):
    def install(before_reply=None):
        sent = []

        def post(url, *, json, **kwargs):
            assert url == URL
            sent.append(json["text"]["content"])
            if before_reply is not None:
                before_reply()
            return SimpleNamespace(status_code=200, json=lambda: {"errcode": 0})

        monkeypatch.setattr(sender_module.requests, "post", post)
        return sent

    return install


def test_concurrent_first_send_creates_one_worker_and_keeps_segments_together(
    monkeypatch, route, transport
):
    notifier, target, registry, thread_attr = route
    sent = transport()
    ready = threading.Barrier(4, timeout=5)
    constructing = threading.Barrier(4, timeout=0.2)
    workers = []
    limiters = []
    worker_name = "WebhookManager" if isinstance(target, str) else "WeComWebhookPool"
    real_worker = getattr(notifier_module, worker_name)
    real_limiter = notifier_module.RateLimiter

    def create_worker(**kwargs):
        worker = real_worker(**kwargs)
        workers.append(worker)
        return worker

    def create_limiter():
        # Hold the first cache miss open for the other producers. With the fix
        # they cannot enter the constructor, so only the bounded wait expires.
        try:
            constructing.wait()
        except threading.BrokenBarrierError:
            pass
        limiter = real_limiter()
        limiters.append(limiter)
        return limiter

    def send(char):
        ready.wait()
        return notifier.send_text(target, char * 2400)

    monkeypatch.setattr(notifier_module, worker_name, create_worker)
    monkeypatch.setattr(notifier_module, "RateLimiter", create_limiter)
    monkeypatch.setattr(notifier_module, "Message", functools.partial(Message, segment_interval=0))
    try:
        with ThreadPoolExecutor(max_workers=4) as callers:
            results = list(callers.map(send, "abcd"))
        assert all(result.wait(10) and result.is_success() for result in results)
        notifier.stop_all()
        assert not any(getattr(worker, thread_attr).is_alive() for worker in workers)
        assert len(workers) == len(limiters) == 1
        assert list(registry.values()) == workers
        assert notifier.rate_limiters == {URL: limiters[0]}
        groups = [(char, len(list(segments))) for char, segments in groupby(sent, key=lambda s: s[-1])]
        assert sorted(groups) == [(char, 2) for char in "abcd"]
    finally:
        for worker in workers:
            if getattr(worker, thread_attr).is_alive():
                worker.stop()


@pytest.mark.parametrize("use_context", [False, True], ids=["explicit-stop", "context-exit"])
def test_stop_drains_messages_already_enqueued(route, transport, use_context):
    notifier, target, registry, thread_attr = route
    entered = threading.Event()

    def reply_after_stop():
        entered.set()
        assert next(iter(registry.values()))._stop_flag.wait(5)

    sent = transport(reply_after_stop)
    with (notifier if use_context else nullcontext(notifier)):
        results = [notifier.send_text(target, "0")]
        assert entered.wait(2)
        results.extend(notifier.send_text(target, str(i)) for i in range(1, 4))
    if not use_context:
        assert notifier.stop_all() == (True, None)

    worker = next(iter(registry.values()))
    assert not getattr(worker, thread_attr).is_alive()
    assert all(result.wait(0) and result.is_success() for result in results)
    assert sent == ["0", "1", "2", "3"]


def _shorten_drain_join(monkeypatch, thread):
    real_join = thread.join

    def join(timeout=None):
        # Exercise real draining; these cases check the timeout outcome, not its duration.
        real_join(timeout=0.5 if timeout == 5 else timeout)

    monkeypatch.setattr(thread, "join", join)


def test_stop_timeout_fails_inflight_and_queued_results(monkeypatch, route, transport):
    notifier, target, registry, thread_attr = route
    entered, release = threading.Event(), threading.Event()

    def hold_response():
        entered.set()
        assert release.wait(15)

    sent = transport(hold_response)
    try:
        inflight = notifier.send_text(target, "inflight")
        assert entered.wait(2)
        queued = notifier.send_text(target, "queued")
        assert not inflight.wait(0) and not queued.wait(0)
        thread = getattr(next(iter(registry.values())), thread_attr)
        _shorten_drain_join(monkeypatch, thread)
        notifier.stop_all()
        assert thread.is_alive()
        for result in (inflight, queued):
            assert result.wait(0) and result.error == STOP_TIMEOUT
            assert result.is_success() is False
    finally:
        release.set()

    thread.join(timeout=2)
    assert not thread.is_alive()
    assert inflight.error == queued.error == STOP_TIMEOUT
    assert sent == ["inflight"]


@pytest.mark.parametrize("mode", [
    "single", "pool", "pool-retry", "single-mention", "pool-mention", "pool-hook",
])
def test_stop_timeout_blocks_later_posts_and_freezes_fields(monkeypatch, mode):
    entered, release = threading.Event(), threading.Event()
    sent = []
    mention = mode.endswith(("-mention", "-hook"))
    prefix = "(Page 1/2)\n"
    expected = [{"msgtype": "text", "text": {"content": prefix + "x" * (2048 - len(prefix))}}]
    if mention:
        expected = [{"msgtype": "markdown_v2", "markdown_v2": {"content": "hello"}}]
    if mode == "pool-hook":
        expected.append({"msgtype": "text", "text": {"content": "", "mentioned_list": ["@all"]}})

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            sent.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if len(sent) == len(expected):
                entered.set()
                assert release.wait(15)
            self.send_response(500 if mode == "pool-retry" and len(sent) == 1 else 200)
            self.end_headers()
            self.wfile.write(b'{"errcode": 0}')

    with HTTPServer(("127.0.0.1", 0), Receiver) as server, notifier_module.WeComNotifier(max_retries=0) as notifier:
        server_thread = threading.Thread(
            target=functools.partial(server.serve_forever, poll_interval=0.02), daemon=True,
        )
        server_thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/webhook"
            single = mode.startswith("single")
            urls = [url, url + "/backup"] if mode == "pool-retry" else [url]
            target = url if single else urls
            result = (notifier.send_markdown(target, "hello", mention_all=True) if mention
                      else notifier.send_text(target, "x" * 2400))
            registry = notifier.webhook_managers if single else notifier.webhook_pools
            worker = next(iter(registry.values()))
            thread = worker.worker_thread if single else worker.scheduler_thread
            assert entered.wait(2) and not result.wait(0)
            _shorten_drain_join(monkeypatch, thread)
            # 停机现在会强杀 HTTP 子进程；队列线程可能已经收尾，不以其存活证明超时。
            assert notifier.stop_all() == (False, STOP_TIMEOUT)
            assert result.wait(0) and result.error == STOP_TIMEOUT and not result.is_success()
            fields = (len(result.used_webhooks), result.segment_count)
            assert fields == (0, 0)
            release.set()
            thread.join(timeout=2)
            assert not thread.is_alive()
            assert result.error == STOP_TIMEOUT and not result.is_success()
            assert (len(result.used_webhooks), result.segment_count) == fields
            assert sent == expected
        finally:
            release.set()
            server.shutdown()
            server_thread.join()


def test_send_and_direct_enqueue_after_stop_fail_immediately(route, transport):
    notifier, target, registry, _ = route
    sent = transport()
    assert notifier.send_text(target, "before", async_send=False).is_success()
    worker = next(iter(registry.values()))
    notifier.stop_all()

    cold_url = URL + "/new"
    cold_target = cold_url if isinstance(target, str) else [cold_url]
    for send in (
        lambda: notifier.send_text(target, "warm"),
        lambda: notifier.send_text(cold_target, "cold"),
        lambda: notifier.send_markdown(target, "markdown"),
        lambda: notifier.send_image(target, image_path="must-not-be-read.png"),
        lambda: worker.enqueue(Message(content="direct", msg_type="text")),
    ):
        result = send()
        assert result.wait(timeout=2)  # wait reports completion, not delivery success.
        assert result.wait(timeout=0)  # Must not need to wait at all.
        assert result.is_success() is False
        assert result.error == STOPPED
    assert list(registry.values()) == [worker]
    assert sent == ["before"]


def _post_hook_quota_sleep(thread):
    """工作线程正卡在 @all 钩子里的 time.sleep（选择 webhook 或 acquire）。"""
    frame = sys._current_frames().get(thread.ident)
    if frame is None:
        return False, []
    top = linecache.getline(frame.f_code.co_filename, frame.f_lineno)
    names = []
    while frame is not None:
        names.append(frame.f_code.co_name)
        frame = frame.f_back
    return "_post_send_hook" in names and "time.sleep" in top, names


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(
        target=functools.partial(server.serve_forever, poll_interval=0.02), daemon=True,
    )
    thread.start()
    return server, thread


@pytest.mark.parametrize("mode", ["single", "pool"])
def test_stop_timeout_aborts_sender_retry_before_second_post(mode):
    """停机必须中止正在等响应的进程，不等待原 HTTP 截止时间或重试 POST。"""
    recorded = []
    first = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            recorded.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            first.set()
            time.sleep(30)

        def log_message(self, _format, *_args):
            return

    server, server_thread = _serve(Handler)
    url = f"http://127.0.0.1:{server.server_port}/webhook"
    try:
        # 读超时必须长于 stop_all 的 5 秒，失败终态才会先于重试发布。
        with notifier_module.WeComNotifier(max_retries=1, retry_delay=0.2) as notifier:
            notifier.sender.timeout = 12
            target = url if mode == "single" else [url]
            result = notifier.send_text(target, "retry-once")
            assert first.wait(2) and len(recorded) == 1 and not result.wait(0)
            registry = notifier.webhook_managers if mode == "single" else notifier.webhook_pools
            worker = next(iter(registry.values()))
            thread = worker.worker_thread if mode == "single" else worker.scheduler_thread
            started = time.monotonic()
            assert notifier.stop_all() == (False, STOP_TIMEOUT)
            assert 4.5 <= time.monotonic() - started < 7.5
            assert result.wait(0) and result.error == STOP_TIMEOUT and result.is_success() is False
            assert (result.used_webhooks, result.segment_count) == ([], 0)
            thread.join(timeout=3)
            assert not thread.is_alive()
            assert recorded == [{"msgtype": "text", "text": {"content": "retry-once"}}]
            assert result.error == STOP_TIMEOUT and result.is_success() is False
            assert (result.used_webhooks, result.segment_count) == ([], 0)
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)


@pytest.mark.parametrize("mode", ["single", "pool"])
def test_debug_sink_block_across_stop_timeout_never_second_post(mode):
    """同步 DEBUG sink 阻塞跨过停机超时后，释放 sink 也不得发出下一次 POST。"""
    recorded = []
    sink_blocked = threading.Event()
    release = threading.Event()
    first = ({"msgtype": "text", "text": {"content": "conn-drop"}} if mode == "single"
             else {"msgtype": "markdown_v2", "markdown_v2": {"content": "hello"}})

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            recorded.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if mode == "pool":
                payload = b'{"errcode":0}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.close_connection = True  # 中断首连，逼出第二次 Sending request 日志

        def log_message(self, _format, *_args):
            return

    server, server_thread = _serve(Handler)
    url = f"http://127.0.0.1:{server.server_port}/webhook"
    sending_logs = []

    def blocking_sink(message):
        # filter 在 loguru handler 锁之前执行，非 Sending request 日志不得进入本 sink，
        # 否则 stop_all 主线程日志会被阻塞中的 handler 锁卡住。
        sending_logs.append(message.record["message"])
        if len(sending_logs) == 2:
            sink_blocked.set()
            release.wait(15)

    sink_id = loguru_logger.add(
        blocking_sink, level="DEBUG",
        filter=lambda record: (
            record["extra"].get("library") == "wecom_notifier"
            and record["message"].startswith("Sending request to webhook_id=")
        ),
    )
    try:
        with notifier_module.WeComNotifier(max_retries=1, retry_delay=0.2) as notifier:
            target = url if mode == "single" else [url]
            if mode == "single":
                result = notifier.send_text(target, "conn-drop")
            else:
                result = notifier.send_markdown(target, "hello", mention_all=True)
            registry = notifier.webhook_managers if mode == "single" else notifier.webhook_pools
            thread = getattr(next(iter(registry.values())),
                             "worker_thread" if mode == "single" else "scheduler_thread")
            assert sink_blocked.wait(5)
            assert recorded == [first]  # 第二次 POST 仍卡在同步 DEBUG sink 里
            started = time.monotonic()
            notifier.stop_all()
            assert 4.5 <= time.monotonic() - started < 7.5
            assert result.wait(0) and result.error == STOP_TIMEOUT and result.is_success() is False
            frozen = (result.used_webhooks, result.segment_count)
            release.set()
            thread.join(timeout=10)
            assert not thread.is_alive()
            assert recorded == [first]  # 释放 sink 后接收端也没有收到第二次 POST
            assert (result.used_webhooks, result.segment_count) == frozen
            assert result.error == STOP_TIMEOUT and result.is_success() is False
    finally:
        release.set()
        loguru_logger.remove(sink_id)
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)


def test_pool_mention_all_aborts_after_quota_wait():
    """正文已发出、@all 仍在真实配额等待时停机，窗口过后也不补发 @all。"""
    recorded = []
    body = threading.Event()
    markdown = {"msgtype": "markdown_v2", "markdown_v2": {"content": "hello"}}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            recorded.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body.set()
            payload = b'{"errcode":0}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, _format, *_args):
            return

    server, server_thread = _serve(Handler)
    url = f"http://127.0.0.1:{server.server_port}/webhook"
    try:
        with notifier_module.WeComNotifier(max_retries=0) as notifier:
            limiter = notifier._get_or_create_rate_limiter(url)
            limiter.time_window = 8  # 真实滑动窗口，只把 60 秒收成短于停机后续观察的长度。
            for _ in range(limiter.max_count - 1):
                limiter.acquire()
            result = notifier.send_markdown([url], "hello", mention_all=True)
            assert body.wait(2)
            assert recorded == [markdown]
            assert limiter.get_available_count() == 0
            worker = next(iter(notifier.webhook_pools.values()))
            thread = worker.scheduler_thread
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                waiting, names = _post_hook_quota_sleep(thread)
                if waiting:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError(f"@all did not enter quota wait: {names}")
            assert recorded == [markdown]
            started = time.monotonic()
            notifier.stop_all()
            assert 4.5 <= time.monotonic() - started < 7.5
            assert result.wait(0) and result.error == STOP_TIMEOUT and result.is_success() is False
            assert result.used_webhooks == [] and result.segment_count == 0
            thread.join(timeout=10)
            assert not thread.is_alive()
            assert recorded == [markdown]
            assert result.error == STOP_TIMEOUT and result.is_success() is False
            assert result.used_webhooks == [] and result.segment_count == 0
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
