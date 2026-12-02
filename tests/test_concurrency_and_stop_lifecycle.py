import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import groupby
from types import SimpleNamespace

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
def transport(monkeypatch):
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
    constructing = threading.Barrier(4, timeout=2)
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
        notifier.stop_all()

    worker = next(iter(registry.values()))
    assert not getattr(worker, thread_attr).is_alive()
    assert all(result.wait(0) and result.is_success() for result in results)
    assert sent == ["0", "1", "2", "3"]


def test_stop_timeout_fails_inflight_and_queued_results(route, transport):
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
        notifier.stop_all()
        thread = getattr(next(iter(registry.values())), thread_attr)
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
def test_stop_timeout_blocks_later_posts_and_freezes_fields(mode):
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
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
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
            notifier.stop_all()
            assert thread.is_alive()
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
