import functools
import json
from unittest.mock import Mock

import pytest
import requests

from wecom_notifier.core.models import SegmentInfo
from wecom_notifier.platforms.wecom import notifier as wecom_notifier_module
from wecom_notifier.platforms.wecom.models import Message
from wecom_notifier.platforms.wecom.notifier import WeComNotifier
from wecom_notifier.platforms.wecom.pool import WeComWebhookPool


def resource(name, priority):
    return Mock(
        url=f"https://example.invalid/{name}",
        is_available=Mock(return_value=True),
        get_priority_score=Mock(return_value=priority),
        rate_limiter=Mock(get_available_count=Mock(return_value=1)),
    )


@pytest.mark.parametrize("retry_to", ["a", "c", None], ids=["reuse-a", "record-c", "no-alternative"])
def test_retry_excludes_only_current_segment_failure(retry_to):
    a = resource("a", 4)
    b = resource("b", 3)
    # A starts ahead of B; once A has sent segment 1, B ranks first.
    a.get_priority_score.side_effect = lambda: 1 if a.mark_success.called else 4
    if retry_to is None:
        a.is_available.side_effect = lambda: not a.mark_success.called
    resources = [a, b]
    retry_webhook = a if retry_to == "a" else None
    if retry_to == "c":
        retry_webhook = resource("c", 2)
        resources.append(retry_webhook)

    segmenter = Mock()
    segmenter._segment_bounded.return_value = [
        SegmentInfo("first", is_first=True),
        SegmentInfo("second", is_last=True),
    ]
    # B still reports available after failure, so cooldown cannot mask a missing exclusion.
    sender = Mock()
    sender.send_text.side_effect = lambda url, *args, **kwargs: (
        (False, "send failed") if url == b.url else (True, None)
    )
    pool = WeComWebhookPool(resources, sender, segmenter)
    try:
        result = pool.enqueue(Message("first\nsecond", "text", segment_interval=0))
        assert result.wait(2)
    finally:
        pool.stop()

    attempts = [args for args, _ in sender.send_text.call_args_list]
    if retry_webhook is None:
        assert attempts == [(a.url, "first"), (b.url, "second")]
        assert result.success is False
        assert result.error == "Segment 2/2 failed on all webhooks: send failed"
    else:
        assert attempts == [(a.url, "first"), (b.url, "second"), (retry_webhook.url, "second")]
        assert result.is_success()
        assert result.segment_count == 2
        assert set(result.used_webhooks) == {a.url, retry_webhook.url}


@pytest.mark.parametrize("duplicate_a", [False, True], ids=["reuse-a", "skip-failed-duplicate-a"])
def test_public_pool_retry_posts_each_page_to_a_url_at_most_once(
    monkeypatch, duplicate_a, inline_wecom_http
):
    a = "https://example.invalid/cgi-bin/webhook/send?key=a"
    b = "https://example.invalid/cgi-bin/webhook/send?key=b"
    urls = [a, a, b] if duplicate_a else [a, b]
    page_two_failures = {a, b} if duplicate_a else {b}
    first = "首" * 400 + "\n"
    second = "尾" * 400
    prepared = []

    def send(_session, request, **_kwargs):
        prepared.append(request)
        errcode = 93000 if len(prepared) > 1 and request.url in page_two_failures else 0
        return Mock(status_code=200, json=Mock(return_value={"errcode": errcode}))

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr(
        wecom_notifier_module,
        "Message",
        functools.partial(Message, segment_interval=0),
    )
    # A wins the initial quota tie; both A resources share the quota spent on page 1.
    with WeComNotifier(max_retries=0) as notifier:
        result = notifier.send_text(urls, first + second)
        assert result.wait(5)

    assert all(isinstance(request, requests.PreparedRequest) for request in prepared)
    assert [(request.method, request.url) for request in prepared] == [
        ("POST", a), ("POST", b), ("POST", a),
    ]
    assert all(isinstance(request.body, bytes) for request in prepared)
    first_request, failed_request, retried_request = prepared
    assert json.loads(first_request.body) == {"msgtype": "text", "text": {"content": f"(Page 1/2)\n{first}"}}
    assert json.loads(failed_request.body) == {"msgtype": "text", "text": {"content": f"(Page 2/2)\n{second}"}}
    assert retried_request.body == failed_request.body
    if duplicate_a:
        assert result.success is False
        assert result.error == "Segment 2/2 failed on all webhooks: Invalid webhook (code 93000)"
    else:
        assert result.is_success()
        assert result.segment_count == 2
        assert set(result.used_webhooks) == {a}
