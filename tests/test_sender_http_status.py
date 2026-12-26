"""验证公开发送入口的 HTTP 状态与业务码判据。"""
import json

import pytest
import requests

from wecom_notifier.platforms.feishu.notifier import FeishuNotifier
from wecom_notifier.platforms.wecom.notifier import WeComNotifier


pytestmark = pytest.mark.usefixtures("inline_wecom_http", "fast_feishu_stop")

CONTENT = "状态码测试"
FEISHU_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/fake"
FEISHU_PAYLOAD = {"msg_type": "text", "content": {"text": CONTENT}}


@pytest.fixture(params=[
    pytest.param(
        (
            WeComNotifier,
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fake",
            {"msgtype": "text", "text": {"content": CONTENT}},
            {"errcode": 0, "errmsg": "ok"},
            {"errcode": 93000},
        ),
        id="wecom",
    ),
    pytest.param(
        (FeishuNotifier, FEISHU_URL, FEISHU_PAYLOAD, {"code": 0}, {"code": 9499}),
        id="feishu",
    ),
    pytest.param(
        (FeishuNotifier, FEISHU_URL, FEISHU_PAYLOAD, {"StatusCode": 0}, {"StatusCode": 9499}),
        id="feishu-legacy",
    ),
])
def platform(request):
    return request.param


def _send_text_and_check_request(monkeypatch, notifier_type, url, payload, status_code, response_body):
    prepared = []

    def send(_session, request, **_kwargs):
        prepared.append(request)
        response = requests.Response()
        response.status_code = status_code
        response.url = request.url
        response.request = request
        response._content = response_body
        return response

    monkeypatch.setattr(requests.sessions.Session, "send", send)
    notifier = notifier_type(max_retries=2, retry_delay=0)
    try:
        result = notifier.send_text(url, CONTENT, async_send=False)
    finally:
        notifier.stop_all()

    [request] = prepared  # 非 2xx 也只能发一次，即使配置了重试。
    assert isinstance(request, requests.PreparedRequest)
    assert request.method == "POST"
    assert request.url == url
    assert isinstance(request.body, bytes)
    assert json.loads(request.body) == payload
    return result


@pytest.mark.parametrize(
    "status_code,body_kind",
    [(503, "success"), (503, "not-json"), (199, "success"), (300, "success")],
)
def test_send_text_requires_http_and_business_success(monkeypatch, platform, status_code, body_kind):
    notifier_type, url, payload, success_body, _ = platform
    body = (
        json.dumps(success_body).encode("utf-8") if body_kind == "success" else b"gateway unavailable"
    )
    result = _send_text_and_check_request(monkeypatch, notifier_type, url, payload, status_code, body)

    assert result.is_success() is False
    assert result.error and f"HTTP {status_code}" in result.error


@pytest.mark.parametrize(
    "status_code,business_success",
    [(200, True), (299, True), (200, False)],
)
def test_send_text_2xx_keeps_business_code_semantics(
    monkeypatch, platform, status_code, business_success,
):
    notifier_type, url, payload, success_body, rejected_body = platform
    body = json.dumps(success_body if business_success else rejected_body).encode("utf-8")
    result = _send_text_and_check_request(monkeypatch, notifier_type, url, payload, status_code, body)

    assert result.is_success() is business_success
    if business_success:
        assert result.error is None
    else:
        assert result.error and str(next(iter(rejected_body.values()))) in result.error
