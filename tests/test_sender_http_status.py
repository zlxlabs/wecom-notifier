"""验证公开发送入口的 HTTP 状态与业务码判据。"""
import json

import pytest
import requests

from wecom_notifier.platforms.feishu.notifier import FeishuNotifier
from wecom_notifier.platforms.wecom.notifier import WeComNotifier


CONTENT = "状态码测试"
FEISHU_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/fake"
FEISHU_PAYLOAD = {"msg_type": "text", "content": {"text": CONTENT}}


@pytest.mark.parametrize(
    "notifier_type,url,payload,success_body,rejected_body",
    [
        pytest.param(
            WeComNotifier,
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fake",
            {"msgtype": "text", "text": {"content": CONTENT}},
            {"errcode": 0, "errmsg": "ok"},
            {"errcode": 93000},
            id="wecom",
        ),
        pytest.param(
            FeishuNotifier, FEISHU_URL, FEISHU_PAYLOAD,
            {"code": 0}, {"code": 9499}, id="feishu",
        ),
        pytest.param(
            FeishuNotifier, FEISHU_URL, FEISHU_PAYLOAD,
            {"StatusCode": 0}, {"StatusCode": 9499}, id="feishu-legacy",
        ),
    ],
)
@pytest.mark.parametrize(
    "status_code,body_kind",
    [
        (503, "success"),
        (503, "not-json"),
        (199, "success"),
        (300, "success"),
        (200, "success"),
        (299, "success"),
        (200, "rejected"),
    ],
)
def test_send_text_requires_http_and_business_success(
    monkeypatch, notifier_type, url, payload, success_body, rejected_body,
    status_code, body_kind,
):
    bodies = {
        "success": json.dumps(success_body).encode("utf-8"),
        "rejected": json.dumps(rejected_body).encode("utf-8"),
        "not-json": b"gateway unavailable",
    }
    prepared = []

    def send(_session, request, **_kwargs):
        prepared.append(request)
        response = requests.Response()
        response.status_code = status_code
        response.url = request.url
        response.request = request
        response._content = bodies[body_kind]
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

    if status_code in (199, 300, 503):
        assert result.is_success() is False
        assert result.error and f"HTTP {status_code}" in result.error
    elif body_kind == "rejected":
        assert result.is_success() is False
        assert result.error and str(next(iter(rejected_body.values()))) in result.error
    else:
        assert result.is_success() is True
        assert result.error is None
