import functools
import json
import multiprocessing
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from wecom_notifier.platforms.wecom import sender
from wecom_notifier.platforms.wecom.notifier import WeComNotifier


def _stall_first_child(worker, marker, stall, pipe):
    first = not marker.exists()

    def record(stage, host):
        with marker.open("a") as events:
            events.write(f"{stage} {os.getpid()} {host}\n")

    if first and stall == "pipe":
        record("before_recv", "-")
        threading.Event().wait()

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        record("entered_dns", host)
        if first:
            threading.Event().wait()
        return real_getaddrinfo("127.0.0.1", port, *args, **kwargs)

    socket.getaddrinfo = getaddrinfo
    worker(pipe)


@pytest.mark.parametrize("stall", ["dns", "pipe"])
def test_send_timeout_reaps_worker_and_same_queue_recovers(monkeypatch, tmp_path, stall):
    marker = tmp_path / "events"
    wrapped = functools.partial(_stall_first_child, getattr(sender, "_http_worker", None), marker, stall)
    monkeypatch.setattr(sender, "_http_worker", wrapped, raising=False)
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
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host = f"localhost:{server.server_port}"
        path = "/webhook?key=local-fake"
        url = f"http://{host}{path}"
        try:
            with WeComNotifier(max_retries=0) as notifier:
                notifier.sender.timeout = 2
                started = time.monotonic()
                if stall == "dns":
                    failed = notifier.send_text(url, "blocked in DNS")
                else:
                    # 大于管道缓冲区：只 poll 响应而不限制 send 的实现会卡住。
                    failed = notifier.send_image(url, image_base64="AAAA" * (512 * 1024))
                assert failed.wait(4) and time.monotonic() - started < 4
                assert not failed.is_success() and "Request timeout" in failed.error
                stage, first_pid, hostname = marker.read_text().split()
                assert (stage, hostname) == (
                    ("entered_dns", "localhost") if stall == "dns" else ("before_recv", "-")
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
            assert {int(first_pid), int(next_pid)}.isdisjoint(
                process.pid for process in multiprocessing.active_children()
            )
        finally:
            server.shutdown()
