import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from wecom_notifier.platforms.feishu import FeishuNotifier, FeishuSender, FeishuMessageConverter
from wecom_notifier.platforms.feishu import notifier as notifier_module, sender as sender_module
from wecom_notifier.platforms.feishu.notifier import FeishuMessage

URL = "https://feishu.invalid/hook/test"


def response(code=0):
    return SimpleNamespace(status_code=200, json=lambda: {"code": code})


@pytest.fixture
def notifier(monkeypatch):
    monkeypatch.setattr(requests, "post", Mock(return_value=response()))
    instance = FeishuNotifier()
    yield instance
    instance.stop_all()


@pytest.mark.parametrize("already_used", [False, True])
def test_stopped_notifier_rejects_sync_send(notifier, monkeypatch, already_used):
    count = 4 if already_used else 0
    for _ in range(count):
        first = notifier.send_text(URL, "before")
        assert first.wait(1) and first.success is True
    logger = Mock()
    monkeypatch.setattr(notifier, "logger", logger)
    notifier.stop_all()

    results = []
    caller = threading.Thread(
        target=lambda: results.append(notifier.send_text(URL, "after", async_send=False)),
        daemon=True,
    )
    caller.start()
    caller.join(0.5)
    assert not caller.is_alive(), "sync send hung on a stopped worker"
    assert results[0].success is False
    assert "FEISHU-STOPPED-REJECT" in results[0].error
    assert "FEISHU-STOPPED-REJECT" in str(logger.warning.call_args)
    assert len(notifier._managers) == int(already_used)
    assert requests.post.call_count == count


def test_stop_drains_accepted_messages_and_releases_results(notifier, monkeypatch):
    monkeypatch.setattr(notifier_module.DualRateLimiter, "acquire", lambda self: None)
    entered, release = threading.Event(), threading.Event()

    def post(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return response()

    monkeypatch.setattr(requests, "post", Mock(side_effect=post))
    first = notifier.send_text(URL, "first")
    assert entered.wait(1)
    manager = notifier._managers[URL]
    queued = [notifier.send_text(URL, str(i)) for i in range(20)]
    stopper = threading.Thread(target=notifier.stop_all, daemon=True)
    stopper.start()
    try:
        assert manager._stop_flag.wait(1)
        rejected = manager.enqueue(FeishuMessage("late", "text"))
        assert rejected.success is False
    finally:
        release.set()
        stopper.join(2)
    assert not stopper.is_alive()
    assert all(result.success is True and result.segment_count == 1 for result in [first, *queued])
    assert not manager._pending_results
    assert requests.post.call_count == 21
    assert manager.message_queue.unfinished_tasks == 0


def test_successful_results_are_released_before_stop(notifier):
    results = [notifier.send_text(URL, str(i)) for i in range(5)]
    assert all(result.wait(1) and result.success is True for result in results)
    assert not notifier._managers[URL]._pending_results


@pytest.mark.parametrize("late_code", [0, 9499, None])
def test_stop_timeout_freezes_partial_progress_and_skips_queued_posts(notifier, monkeypatch, late_code):
    entered, release = threading.Event(), threading.Event()
    posts = []

    def post(_url, *, json, **kwargs):
        posts.append(json["content"]["text"])
        if len(posts) == 2:
            entered.set()
            assert release.wait(2)
            if late_code is None:
                raise requests.Timeout()
            return response(late_code)
        return response()

    monkeypatch.setattr(requests, "post", post)
    active = notifier.send_text(URL, "x" * 41000)
    manager = notifier._managers[URL]
    join = manager.worker_thread.join
    try:
        assert entered.wait(1)
        queued = notifier.send_text(URL, "queued")
        monkeypatch.setattr(manager.worker_thread, "join", lambda timeout: join(0))
        manager.stop()
        assert active.wait(0) and active.success is False
        assert active.segment_count == 1
        assert queued.wait(0) and queued.success is False
        assert not manager._pending_results
        frozen_error = active.error
    finally:
        release.set()
        join(1)
    assert not manager.worker_thread.is_alive()
    assert (active.success, active.segment_count, active.error) == (False, 1, frozen_error)
    assert len(posts) == 2


@pytest.mark.parametrize("code", [0, 9499])
def test_segment_count_tracks_each_successful_post(notifier, code):
    requests.post.side_effect = [response(), response(code)]
    result = notifier.send_text(URL, "x" * 21000)
    assert result.wait(1) and result.success is (code == 0)
    assert result.segment_count == (1 if code else 2)
    if code:
        assert "1/2 segments sent" in result.error
        assert "9499" in result.error
    assert requests.post.call_count == 2
    assert not notifier._managers[URL]._pending_results


@pytest.mark.parametrize("body,budget,passes", [
    ("|h|\n|-|\n" + "|xx|\n" * 8 + "z" * 8, 30, [9, 10, 9]),
    ("[x](https://example.t)" * 99 + "z" * 15, 54, [99, 100, 100]),
])
def test_card_planning_survives_title_width_boundary(notifier, monkeypatch, body, budget, passes):
    assert notifier.send_text(URL, "warmup").wait(1)
    manager = notifier._managers[URL]
    message = FeishuMessage(body, "interactive", title="Test")
    limit = notifier.sender._card_body_size(URL, "", message.title, message.template) + budget
    monkeypatch.setattr(notifier_module, "_MAX_REQUEST_BODY_BYTES", limit)
    original = notifier.segmenter._segment_bounded
    counts = []

    def count_pass(*args, **kwargs):
        assert len(counts) < 3, "card pagination re-entered an earlier width"
        segments = original(*args, **kwargs)
        counts.append(len(segments))
        return segments

    monkeypatch.setattr(notifier.segmenter, "_segment_bounded", count_pass)
    plans = manager._plan_segments(message, body)
    assert counts == passes
    assert len(plans) == passes[-1]
    for i, (segment, title) in enumerate(plans, 1):
        assert (segment.page_number, segment.total_pages) == (i, len(plans))
        assert title == f"Test ({i}/{len(plans)})"
        assert notifier.sender._card_body_size(URL, segment.content, title, message.template) <= limit


def test_mentions_are_snapshotted_and_escaped_at_send(notifier):
    entered, release = threading.Event(), threading.Event()

    def first_post(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        requests.post.side_effect = None
        return response()

    requests.post.side_effect = first_post
    notifier.send_text(URL, "first")
    try:
        assert entered.wait(1)
        mentions = ['user"<&\'>', "all"]
        result = notifier.send_text(URL, "body", mention_all=True, mentions=mentions)
        mentions[:] = ["different"]
    finally:
        release.set()
    assert result.wait(1) and result.success is True
    text = requests.post.call_args.kwargs["json"]["content"]["text"]
    assert text == '<at user_id="all">所有人</at> <at user_id="user&quot;&lt;&amp;&#x27;&gt;"></at> body'
    _, converted, _ = FeishuMessageConverter().prepare_send_params(
        "text", "body", {"mention_all": True, "feishu": {"mentions": ['user"<&\'>', "all"]}},
    )
    assert converted == text


def test_stop_interrupts_11232_and_does_not_send_queued_messages(notifier, monkeypatch):
    waiting, release_legacy_sleep = threading.Event(), threading.Event()
    post = Mock(side_effect=lambda url, **kwargs: response(11232 if url == URL else 0))
    monkeypatch.setattr(requests, "post", post)
    manager = notifier._get_or_create_manager(URL)
    wait = manager._stop_flag.wait

    def observe_wait(delay=None):
        if delay == sender_module.RATE_LIMIT_WAIT_TIME:
            waiting.set()
        return wait(delay)

    monkeypatch.setattr(manager._stop_flag, "wait", observe_wait)
    monkeypatch.setattr(sender_module, "time", SimpleNamespace(
        sleep=lambda _delay: (waiting.set(), release_legacy_sleep.wait(2)),
    ))
    stopper = threading.Thread(target=notifier.stop_all, daemon=True)
    active = notifier.send_text(URL, "rate limited")
    try:
        assert waiting.wait(1)
        queued = notifier.send_text(URL, "queued")
        other = notifier.send_text(URL + "-other", "not rate limited")
        assert other.wait(1) and other.success is True
        stopper.start()
        stopper.join(0.5)
        assert not stopper.is_alive(), "stop_all waited for the 11232 retry timer"
        assert active.success is False and queued.success is False
        assert "11232" in active.error
        assert [call.args[0] for call in post.call_args_list] == [URL, URL + "-other"]
        assert manager.rate_limiter.minute_limiter.lockout_until > 0
        assert manager.rate_limiter.second_limiter.lockout_until > 0
    finally:
        release_legacy_sleep.set()
        if stopper.ident is not None:
            stopper.join(2)


@pytest.mark.parametrize("first_reply", [response(11232), requests.Timeout()])
def test_sender_refreshes_signature_for_each_actual_post(monkeypatch, first_reply):
    times = iter([1234567890, 1234567955])
    monkeypatch.setattr(sender_module, "time", SimpleNamespace(time=lambda: next(times), sleep=lambda _: None))
    post = Mock(side_effect=[first_reply, response()])
    monkeypatch.setattr(requests, "post", post)
    sender = FeishuSender(secret="test-secret")
    assert sender.send_text(URL, "body") == (True, None)
    signed = [(call.kwargs["json"]["timestamp"], call.kwargs["json"]["sign"]) for call in post.call_args_list]
    assert signed == [(str(t), sender._gen_sign(t)) for t in (1234567890, 1234567955)]
