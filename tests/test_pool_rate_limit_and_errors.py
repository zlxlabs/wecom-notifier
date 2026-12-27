import json
import time
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from wecom_notifier.core import pool_base, rate_limiter
from wecom_notifier.core.models import SendResult
from wecom_notifier.core.protocols import RateLimiterProtocol
from wecom_notifier.core.rate_limiter import RateLimiter
from wecom_notifier.platforms.wecom import resource, sender
from wecom_notifier.platforms.wecom.notifier import WeComNotifier
from wecom_notifier.platforms.wecom.resource import WebhookResource


A = "https://example.invalid/a"
B = "https://example.invalid/b"


@pytest.mark.parametrize("jump", [-3600, 3600])
def test_wall_clock_jump_does_not_change_quota_or_cooldown(monkeypatch, jump):
    wall, now = 10000, 100
    sleeps = []

    def advance(delay):
        nonlocal now
        assert 0 < delay <= 10.1
        sleeps.append(delay)
        now += delay

    clock = SimpleNamespace(time=lambda: wall, monotonic=lambda: now, sleep=advance)
    monkeypatch.setattr(rate_limiter, "time", clock)
    monkeypatch.setattr(resource, "time", clock)
    monkeypatch.setattr(pool_base, "time", clock)
    limiter = RateLimiter(max_count=1, time_window=10)
    webhook = WebhookResource(A, limiter)
    limiter.acquire()
    for _ in range(4):
        webhook.mark_failure()
    wall += jump
    assert not webhook.is_available()
    assert webhook.get_cooldown_remaining() == webhook.COOLDOWN_MAX
    assert limiter.get_available_count() == 0
    assert limiter.get_next_available_time() == wall + 10
    limiter.acquire()
    assert sleeps == [10]
    webhook.mark_success()

    with WeComNotifier() as notifier:
        pool = notifier._get_or_create_pool([A])
        pool.resources[:] = [webhook]
        wait = Mock(side_effect=lambda delay: advance(delay) or False)
        result = SendResult("wall-clock-jump")
        monkeypatch.setattr(result, "wait", lambda delay: wait(delay) if delay else False)
        assert pool._select_best_webhook(result) is webhook
        wait.assert_called_once_with(10)


@pytest.fixture
def script(monkeypatch, inline_wecom_http):
    posts = []

    def setup(responses):
        responses = iter(responses)

        def send(_session, request, **_kwargs):
            posts.append((request.url, json.loads(request.body)))
            reply = next(responses)
            errcode = reply() if callable(reply) else reply
            return Mock(status_code=200, json=Mock(return_value={"errcode": errcode}))

        monkeypatch.setattr(requests.Session, "send", send)
        return posts

    return setup


@pytest.mark.parametrize("code, urls", [(44004, [A]), (93000, [A, B]), (99999, [A, B])])
def test_pool_error_attribution(script, code, urls, monkeypatch):
    posts = script([code, 0, 0])
    with WeComNotifier(max_retries=0) as notifier:
        pool = notifier._get_or_create_pool([A, B])
        logger = Mock(wraps=pool.logger)
        monkeypatch.setattr(pool, "logger", logger)
        result = notifier.send_text([A, B], "first")
        assert result.wait(1)
        assert [url for url, _ in posts] == urls
        a, b = pool.resources
        assert b.consecutive_failures == 0
        assert a.consecutive_failures == int(len(urls) == 2)
        assert a.is_available() == (len(urls) == 1)
        assert result.is_success() == (len(urls) == 2)
        if code == 44004:
            assert "API error 44004" in result.error
            assert any("POOL-CONTENT-ERROR-FASTFAIL" in call.args[0] for call in logger.warning.call_args_list)
            # B has less local quota; the next normal message can still use A.
            for _ in range(2):
                b.rate_limiter.acquire()
            followup = notifier.send_text([A, B], "next")
            assert followup.wait(1) and followup.is_success()
            assert posts[-1][0] == A


@pytest.mark.parametrize("mention_all", [False, True])
def test_pool_switches_immediately_and_drains_on_stop(script, monkeypatch, mention_all):
    monkeypatch.setattr(sender, "RATE_LIMIT_WAIT_TIME", 2)
    second_arrived = Event()

    def second():
        second_arrived.set()
        assert pool._stop_flag.wait(1)
        return 0

    posts = script([0, 45009, second, 0] if mention_all else [45009, second, 0])
    if mention_all:
        # Markdown uses A; pool sends the extra text on B (more quota), then back on A.
        locked, alternate = B, A
    else:
        locked, alternate = A, B
    with WeComNotifier(max_retries=0) as notifier:
        pool = notifier._get_or_create_pool([A, B])
        first = (notifier.send_markdown([A, B], "first", mention_all=True)
                 if mention_all else notifier.send_text([A, B], "first"))
        assert second_arrived.wait(0.5)
        followup = notifier.send_text([A, B], "next")
        target = next(w for w in pool.resources if w.url == locked)
        assert target.rate_limiter.get_available_count() == 0
        assert not target.is_available()
        assert target.get_priority_score() < 0 < target.get_cooldown_remaining()
        assert target.consecutive_failures == 0
        assert notifier.stop_all() == (True, None)
        assert first.is_success() and followup.is_success()
    assert [url for url, _ in posts] == ([A] if mention_all else []) + [locked, alternate, alternate]
    assert posts[-2][1] == posts[-3][1]
    if mention_all:
        assert posts[-2][1]["text"]["mentioned_list"] == ["@all"]


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("retries, stop", [(1, False), (0, False), (1, True)])
def test_one_url_retry_budget_and_stop(script, monkeypatch, pooled, retries, stop):
    duration = 2 if not retries else 0.02
    monkeypatch.setattr(sender, "RATE_LIMIT_WAIT_TIME", duration)
    monkeypatch.setattr(sender, "RATE_LIMIT_MAX_RETRIES", retries)
    received = Event()

    def rate_limited():
        received.set()
        if stop:
            assert worker._stop_flag.wait(1)  # 在本队列已收到停机信号后，才收到 45009。
        return 45009

    posts = script([rate_limited, 0, 0])
    with WeComNotifier(max_retries=0) as notifier:
        target = [A] if pooled else A
        worker = notifier._get_or_create_pool(target) if pooled else notifier._get_or_create_manager(target)
        start = time.monotonic()
        result = notifier.send_text(target, "retry")
        assert received.wait(0.5)
        if stop:
            queued = notifier.send_text(target, "queued")
            stop_start = time.monotonic()
            assert notifier.stop_all() == (True, None)
            assert time.monotonic() - stop_start < 0.5
            assert queued.wait(0) and queued.is_success()
            assert posts[-1][1]["text"]["content"] == "queued"
        assert result.wait(0.5)
        assert result.is_success() == bool(retries)
        assert len(posts) == 1 + retries + int(stop)
        if result.is_success():
            assert time.monotonic() - start >= duration
            assert posts[0] == posts[1]
        else:
            assert notifier.rate_limiters[A].get_available_count() == 0


@pytest.mark.parametrize("pooled", [False, True])
def test_stop_timeout_wakes_rate_limit_wait_and_prevents_posts(script, monkeypatch, pooled):
    monkeypatch.setattr(sender, "RATE_LIMIT_WAIT_TIME", 65)
    posts = script([45009])
    entered_wait = Event()
    original_wait = SendResult.wait

    def observe_wait(result, timeout=None):
        if timeout and timeout > 60:
            entered_wait.set()
        return original_wait(result, timeout)

    monkeypatch.setattr(SendResult, "wait", observe_wait)
    with WeComNotifier(max_retries=0) as notifier:
        target = [A] if pooled else A
        result = notifier.send_text(target, "blocked")
        assert entered_wait.wait(0.5)
        queued = notifier.send_text(target, "queued")
        if pooled:
            thread = notifier.webhook_pools[notifier._make_pool_key(target)].scheduler_thread
        else:
            thread = notifier.webhook_managers[A].worker_thread
        join = thread.join
        # 仍实际等待调度线程；只缩短排空期限，不代替发布结果或唤醒。
        with monkeypatch.context() as patch:
            patch.setattr(thread, "join", lambda timeout: join(0.05))
            outcome = notifier.stop_all()
        assert outcome == (False, "Worker stopped before message completed")
        for pending in (result, queued):
            assert pending.wait(0) and not pending.is_success() and pending.error == outcome[1]
        join(0.5)
        assert not thread.is_alive()
        assert posts == [(A, {"msgtype": "text", "text": {"content": "blocked"}})]


@pytest.mark.parametrize("legacy_timestamp, code", [(None, 0), (100.125, 0), (None, 45009)])
def test_pool_accepts_legacy_rate_limiter_protocol(script, monkeypatch, legacy_timestamp, code):
    quota_ready = False
    waits, acquisitions = [], []

    class LegacyLimiter:
        def acquire(self):
            assert quota_ready
            acquisitions.append(A)

        def get_available_count(self):
            return int(quota_ready)

        def is_available_now(self):
            return quota_ready

    limiter = LegacyLimiter()
    assert isinstance(limiter, RateLimiterProtocol)
    if legacy_timestamp is not None:
        limiter.get_next_available_time = lambda: legacy_timestamp
        monkeypatch.setattr(pool_base, "time", SimpleNamespace(time=lambda: 100))

    original_wait = SendResult.wait

    def release_quota_on_wait(result, timeout=None):
        nonlocal quota_ready
        if timeout and timeout < 1:
            waits.append(timeout)
            quota_ready = True
            return False
        return original_wait(result, timeout)

    monkeypatch.setattr(SendResult, "wait", release_quota_on_wait)
    posts = script([code])
    with WeComNotifier(max_retries=0) as notifier:
        pool = notifier._get_or_create_pool([A])
        pool.resources[0].rate_limiter = limiter
        result = notifier.send_text([A], "legacy")
        assert result.wait(1) and result.is_success() == (code == 0)
        if code:
            assert "45009" in result.error
            assert pool.resources[0].consecutive_failures == 1
    assert waits == [0.05 if legacy_timestamp is None else 0.125]
    assert acquisitions == [A]
    assert [url for url, _ in posts] == [A]


def test_all_locked_pool_waits_for_earliest_unlock_only_up_to_budget(script, monkeypatch):
    now = 100

    def advance(delay):
        nonlocal now
        now += delay
        return False

    monkeypatch.setattr(rate_limiter, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(sender, "RATE_LIMIT_WAIT_TIME", 65)
    monkeypatch.setattr(sender, "RATE_LIMIT_MAX_RETRIES", 1)
    monkeypatch.setattr(sender, "time", SimpleNamespace(sleep=Mock(side_effect=AssertionError("Sender slept"))))
    posts = script([45009, lambda: advance(10) or 45009, 45009])
    with WeComNotifier(max_retries=0) as notifier:
        pool = notifier._get_or_create_pool([A, B])
        pool.resources[0].rate_limiter.acquire()  # B 排在前面，B 也最早解锁。
        wait = Mock(side_effect=advance)
        original_wait = SendResult.wait
        monkeypatch.setattr(SendResult, "wait", lambda result, timeout: (
            wait(timeout) if timeout > 1 else original_wait(result, timeout)
        ))
        result = notifier.send_text([A, B], "all locked")
        assert result.wait(0.5) and not result.is_success()
        assert "45009" in result.error
        wait.assert_called_once_with(55)
        assert [url for url, _ in posts] == [B, A, B]
        assert all(w.consecutive_failures == 0 for w in pool.resources)


def test_content_error_during_mention_all_does_not_resend_or_cool_down(script):
    posts = script([0, 44004])
    with WeComNotifier(max_retries=0) as notifier:
        result = notifier.send_markdown([A, B], "first", mention_all=True)
        assert result.wait(0.5) and not result.is_success()
        pool = notifier._get_or_create_pool([A, B])
        assert all(w.is_available() and w.consecutive_failures == 0 for w in pool.resources)
    assert [url for url, _ in posts] == [A, B]
    assert posts[-1][1]["text"]["mentioned_list"] == ["@all"]


def test_pool_reselects_if_shared_quota_locks_after_selection(script, monkeypatch):
    posts = script([0])
    with WeComNotifier(max_retries=0) as notifier:
        pool = notifier._get_or_create_pool([A, B])
        limiter = pool.resources[0].rate_limiter
        acquire = limiter.acquire

        def lock_before_acquire(**kwargs):
            # 另一条队列在选路快照与实际占配额之间收到了 45009。
            limiter.mark_server_rate_limited(2)
            return acquire(**kwargs)

        monkeypatch.setattr(limiter, "acquire", lock_before_acquire)
        result = notifier.send_text([A, B], "shared quota")
        assert result.wait(0.5) and result.is_success()
    assert [url for url, _ in posts] == [B]


def test_direct_sender_retains_bounded_rate_limit_retry(script, monkeypatch):
    posts = script([45009, 0])
    clock = SimpleNamespace(sleep=Mock())
    monkeypatch.setattr(sender, "time", clock)
    monkeypatch.setattr(sender, "RATE_LIMIT_WAIT_TIME", 65)
    monkeypatch.setattr(sender, "RATE_LIMIT_MAX_RETRIES", 1)
    direct = sender.Sender()
    try:
        assert direct.send_text(A, "direct") == (True, None)
        clock.sleep.assert_called_once_with(65)
        assert posts == [(A, {"msgtype": "text", "text": {"content": "direct"}})] * 2
    finally:
        direct.close()
