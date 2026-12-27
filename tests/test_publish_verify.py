import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
from collections import deque
from contextlib import ExitStack
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socket import socket, socketpair
from threading import Event, Thread
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/verify_pypi_release.py"
VERSION = "1.2.3"
WHEEL = f"wecom_notifier-{VERSION}-py3-none-any.whl"
SDIST = f"wecom_notifier-{VERSION}.tar.gz"
URL = f"https://pypi.org/pypi/wecom-notifier/{VERSION}/json"


@pytest.fixture
def distributions(tmp_path):
    hashes = {}
    for filename, data in [(WHEEL, b"wheel bytes\x00"), (SDIST, b"sdist bytes\xff")]:
        (tmp_path / filename).write_bytes(data)
        hashes[filename] = hashlib.sha256(data).hexdigest()
    return tmp_path, hashes


@pytest.fixture
def wire_response():
    with ExitStack() as connections:
        def open_response(length, initial, *, timeout):
            client, peer = socketpair()
            connections.enter_context(client)
            connections.enter_context(peer)
            client.settimeout(timeout)
            peer.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n".encode() + initial)
            response = connections.enter_context(HTTPResponse(client))
            response.begin()
            return response, peer

        yield open_response


def metadata(hashes, *, name="wecom_notifier", version=VERSION):
    return json.dumps({
        "info": {"name": name, "version": version},
        "urls": [
            {"filename": filename, "digests": {"sha256": digest}}
            for filename, digest in hashes.items()
        ],
    }).encode()


def http_error(status):
    return HTTPError(URL, status, "test response", {}, io.BytesIO())


class Poller:
    def __init__(self, *replies):
        self.replies = deque(replies)
        self.now = 0
        self.calls = []
        self.sleeps = []

    def urlopen(self, request, timeout):
        self.calls.append((request.full_url, timeout))
        reply = self.replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        response = io.BytesIO(reply)
        response.status = 200
        return response

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def verify(self, directory, **options):
        runpy.run_path(str(SCRIPT))["verify_release"](
            VERSION, directory, urlopen=self.urlopen, sleep=self.sleep,
            monotonic=lambda: self.now, **options,
        )


def assert_evidence(output, hashes):
    for filename, digest in hashes.items():
        assert f"Built {filename} sha256={digest}" in output.splitlines()


def test_first_200_verifies_both_files(distributions, capsys, monkeypatch):
    directory, hashes = distributions
    poller = Poller(metadata(hashes))
    open_response = poller.urlopen

    def check_evidence_before_network(request, timeout):
        assert_evidence(capsys.readouterr().out, hashes)
        return open_response(request, timeout)

    monkeypatch.setattr(poller, "urlopen", check_evidence_before_network)
    poller.verify(directory)
    assert poller.calls == [(URL, 20)]
    assert poller.sleeps == []
    assert "PyPI verified both distributions and SHA256 values" in capsys.readouterr().out


@pytest.mark.parametrize("status", [404, 429, 500, 503, 599])
def test_transient_http_error_retries(distributions, status):
    directory, hashes = distributions
    poller = Poller(http_error(status), metadata(hashes))
    poller.verify(directory)
    assert poller.calls == [(URL, 20), (URL, 20)]
    assert poller.sleeps == [10]


def test_url_error_retries(distributions):
    directory, hashes = distributions
    poller = Poller(URLError("temporary DNS failure"), metadata(hashes))
    poller.verify(directory)
    assert poller.calls == [(URL, 20), (URL, 20)]
    assert poller.sleeps == [10]


def test_response_body_timeout_retries(distributions, wire_response, capsys):
    directory, hashes = distributions
    payload = metadata(hashes)
    calls = []
    sleeps = []

    def open_response(request, timeout):
        calls.append((request.full_url, timeout))
        initial = payload[:1] if len(calls) == 1 else payload
        # Shorten only the real socket timeout; verification still has its default 120s budget.
        return wire_response(len(payload), initial, timeout=0.05)[0]

    runpy.run_path(str(SCRIPT))["verify_release"](
        VERSION, directory, urlopen=open_response, sleep=sleeps.append,
    )
    assert calls == [(URL, 20), (URL, 20)]
    assert sleeps == [10]
    output = capsys.readouterr().out
    assert_evidence(output, hashes)
    assert "PyPI verified both distributions and SHA256 values" in output


def test_trickling_response_body_stops_at_total_deadline(distributions, wire_response, capsys):
    directory, hashes = distributions
    payload = metadata(hashes)
    response, peer = wire_response(len(payload), b"", timeout=0.8)
    stopped = Event()
    calls = []

    def open_response(request, timeout):
        calls.append(request.full_url)
        return response

    def trickle():
        # Fragments arrive around .35s, .75s, 1.15s and 1.55s. The third read
        # must time out before its next fragment, not merely check the clock after it.
        for delay, chunk in zip((0.35, 0.4, 0.4, 0.4), (payload[:1], payload[1:2], payload[2:3], payload[3:])):
            if stopped.wait(delay):
                return
            peer.sendall(chunk)

    verify = runpy.run_path(str(SCRIPT))["verify_release"]
    writer = Thread(target=trickle)
    started = monotonic()
    writer.start()
    try:
        with pytest.raises(SystemExit, match=r"timed out after 0\.8s; last observation: TimeoutError:") as failure:
            verify(VERSION, directory, timeout=0.8, interval=0, urlopen=open_response)
        elapsed = monotonic() - started
    finally:
        stopped.set()
        writer.join()

    assert failure.value.code != 0
    assert calls == [URL]
    assert 0.75 <= elapsed < 1.05
    assert_evidence(capsys.readouterr().out, hashes)


@pytest.mark.parametrize("phase", ["headers", "chunked-trailers"])
def test_trickling_http_framing_stops_at_total_deadline(distributions, capsys, monkeypatch, phase):
    directory, hashes = distributions
    payload = metadata(hashes)
    if phase == "headers":
        initial = b"HTTP/1.1 200 OK\r\n"
        final = f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload
    else:
        initial = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            + f"{len(payload):x}\r\n".encode() + payload + b"\r\n0\r\n"
        )
        final = b"\r\n"
    intermediate = (b"X-First: a\r\n", b"X-Second: b\r\n")
    stopped = Event()
    sent = []
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    verify = runpy.run_path(str(SCRIPT))["verify_release"]

    with socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(2)
        local_url = f"http://127.0.0.1:{server.getsockname()[1]}/release"

        def open_response(request, timeout):
            return urlopen(Request(local_url, headers=request.headers), timeout=timeout)

        def trickle():
            conn, _ = server.accept()
            with conn, conn.makefile("rb") as stream:
                conn.settimeout(2)
                for line in stream:
                    if line == b"\r\n":
                        break
                # Every gap is below the socket idle timeout, but the final bytes
                # would arrive after the total deadline (around 1.30s).
                for delay, data in zip((0, 0.25, 0.40, 0.65), (initial, *intermediate, final)):
                    if stopped.wait(delay):
                        return
                    conn.sendall(data)
                    sent.append(data)

        writer = Thread(target=trickle)
        writer.start()
        started = monotonic()
        try:
            with pytest.raises(SystemExit, match=r"timed out after 0\.8s; last observation: TimeoutError:") as failure:
                verify(VERSION, directory, timeout=0.8, urlopen=open_response)
            elapsed = monotonic() - started
        finally:
            stopped.set()
            writer.join()

    assert failure.value.code != 0
    assert 0.75 <= elapsed < 1.05
    assert str(failure.value).endswith("TimeoutError: deadline reached")
    assert sent == [initial, *intermediate]
    assert_evidence(capsys.readouterr().out, hashes)


def test_partial_file_list_retries(distributions):
    directory, hashes = distributions
    poller = Poller(metadata({WHEEL: hashes[WHEEL]}), metadata(hashes))
    poller.verify(directory)
    assert poller.calls == [(URL, 20), (URL, 20)]
    assert poller.sleeps == [10]


def test_404_timeout_retains_evidence(distributions, capsys):
    directory, hashes = distributions
    poller = Poller(http_error(404), http_error(404))
    with pytest.raises(SystemExit, match=r"timed out after 15s; last observation: HTTP 404"):
        poller.verify(directory, timeout=15)
    assert poller.calls == [(URL, 15), (URL, 5)]
    assert poller.sleeps == [10, 5]
    assert_evidence(capsys.readouterr().out, hashes)


def test_partial_timeout_reports_missing_filename(distributions, capsys):
    directory, hashes = distributions
    poller = Poller(metadata({WHEEL: hashes[WHEEL]}))
    with pytest.raises(SystemExit, match=r"last observation: HTTP 200: missing files:") as failure:
        poller.verify(directory, timeout=3)
    assert str(failure.value).endswith(SDIST)
    assert poller.calls == [(URL, 3)]
    assert poller.sleeps == [3]
    assert_evidence(capsys.readouterr().out, hashes)


def test_hash_mismatch_does_not_retry_even_with_a_missing_file(distributions, capsys):
    directory, hashes = distributions
    poller = Poller(metadata({WHEEL: "0" * 64}))
    with pytest.raises(SystemExit, match=r"HTTP 200: SHA256 mismatch for") as failure:
        poller.verify(directory)
    assert str(failure.value).endswith(WHEEL)
    assert poller.calls == [(URL, 20)]
    assert poller.sleeps == []
    assert_evidence(capsys.readouterr().out, hashes)


@pytest.mark.parametrize("status", [400, 403])
def test_non_retryable_http_error_fails_immediately(distributions, capsys, status):
    directory, hashes = distributions
    poller = Poller(http_error(status))
    with pytest.raises(SystemExit, match=rf"verification returned HTTP {status}"):
        poller.verify(directory)
    assert poller.calls == [(URL, 20)]
    assert poller.sleeps == []
    assert_evidence(capsys.readouterr().out, hashes)


@pytest.mark.parametrize("overrides", [{"name": "other-project"}, {"version": "1.2.4"}])
def test_wrong_release_metadata_fails_immediately(distributions, capsys, overrides):
    directory, hashes = distributions
    poller = Poller(metadata(hashes, **overrides))
    with pytest.raises(SystemExit, match=r"HTTP 200: unexpected project or version"):
        poller.verify(directory)
    assert poller.calls == [(URL, 20)]
    assert poller.sleeps == []
    assert_evidence(capsys.readouterr().out, hashes)


def test_oversize_payload_fails_immediately(distributions, capsys):
    directory, hashes = distributions
    poller = Poller(metadata(hashes).ljust(2_000_001, b" "))
    with pytest.raises(SystemExit, match=r"HTTP 200: release metadata exceeded 2000000 bytes"):
        poller.verify(directory)
    assert poller.calls == [(URL, 20)]
    assert poller.sleeps == []
    assert_evidence(capsys.readouterr().out, hashes)


def test_unexpected_published_file_fails_immediately(distributions):
    directory, hashes = distributions
    poller = Poller(metadata({**hashes, "unexpected.whl": "0" * 64}))
    with pytest.raises(SystemExit, match=r"HTTP 200: unexpected files: unexpected\.whl"):
        poller.verify(directory)
    assert poller.calls == [(URL, 20)]
    assert poller.sleeps == []


@pytest.mark.parametrize("position", [0, 2], ids=["bad-digest-first", "bad-digest-last"])
def test_duplicate_published_filename_fails_immediately(distributions, capsys, position):
    directory, hashes = distributions
    release = json.loads(metadata(hashes))
    release["urls"].insert(position, {"filename": WHEEL, "digests": {"sha256": "0" * 64}})
    poller = Poller(json.dumps(release).encode())
    with pytest.raises(SystemExit, match=rf"PyPI HTTP 200: duplicate file entry for {re.escape(WHEEL)}$") as failure:
        poller.verify(directory)
    assert failure.value.code != 0
    assert poller.calls == [(URL, 20)]
    assert poller.sleeps == []
    assert_evidence(capsys.readouterr().out, hashes)


@pytest.mark.parametrize(("urls", "detail"), [
    ({"filename": WHEEL}, "list"),
    (["not an object"], "entry"),
    ([{}], "entry"),
    ([{"filename": 123}], "entry"),
])
def test_invalid_release_file_metadata_fails_immediately(distributions, capsys, urls, detail):
    directory, hashes = distributions
    release = json.loads(metadata(hashes))
    release["urls"] = urls
    poller = Poller(json.dumps(release).encode())
    with pytest.raises(SystemExit, match=rf"PyPI HTTP 200: invalid release file {detail}$") as failure:
        poller.verify(directory)
    assert failure.value.code != 0
    assert poller.calls == [(URL, 20)]
    assert poller.sleeps == []
    assert_evidence(capsys.readouterr().out, hashes)


def test_publish_workflow_passes_version_and_artifact_directory(tmp_path):
    workflow = (ROOT / ".github/workflows/publish.yml").read_text()
    publish = workflow.split("\n  publish:\n", 1)[1]
    checkout = publish.index("      - name: Check out the PyPI verifier")
    checkout_step = publish[checkout:].split("\n      - ", 1)[0]
    assert re.search(r"^          persist-credentials: false[ \t]*$", checkout_step, re.MULTILINE)
    assert not re.search(r"""^\s*['"]?(?:repository|ref)['"]?\s*:""", checkout_step, re.MULTILINE)
    trusted_upload = publish.index("      - name: Publish with PyPI Trusted Publishing")
    step = re.search(
        r"^      - name: Verify published PyPI files and hashes\n        run: (.+)$",
        publish, re.MULTILINE,
    )
    assert step is not None
    assert checkout < trusted_upload < step.start()
    assert "RELEASE_VERSION: ${{ inputs.version }}" in publish
    runner_temp = tmp_path / "runner temp"
    run = step.group(1).replace("${{ runner.temp }}", str(runner_temp))
    result = subprocess.run(
        ["bash", "-ec", 'python() { printf "%s\\0" "$@"; }\n' + run],
        env={**os.environ, "RELEASE_VERSION": VERSION}, cwd=ROOT,
        check=True, stdout=subprocess.PIPE,
    )
    assert result.stdout.split(b"\0") == [
        b"scripts/verify_pypi_release.py", VERSION.encode(),
        os.fsencode(runner_temp / "wecom-notifier-dist"), b"",
    ]


@pytest.mark.parametrize(("codes", "failure"), [
    ({"/ok": 0, "/rejected": 40058}, None),
    ({"/ok": 40058}, r"/ok expected is_success\(\)=True"),
    ({"/ok": 0, "/rejected": 0}, r"/rejected expected is_success\(\)=False"),
], ids=["correct-business-codes", "success-rejected", "rejection-accepted"])
def test_consumer_smoke_checks_real_child_posts_and_business_codes(monkeypatch, codes, failure):
    from wecom_notifier import WeComNotifier

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    posts, requests = [], []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posts.append(payload)
            requests.append((self.path, payload))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"errcode": codes[self.path]}).encode())

    verify = runpy.run_path(str(SCRIPT))["verify_notifications"]
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with WeComNotifier(max_retries=0, retry_delay=0) as notifier:
                args = (notifier, f"http://127.0.0.1:{server.server_port}", posts)
                if failure is None:
                    verify(*args)
                else:
                    with pytest.raises(SystemExit, match=rf"^PYPI-SMOKE-FAILED: {failure}$") as error:
                        verify(*args)
                    exit_code = error.value.code
                    # ExceptionInfo 的 traceback 会让已停机的 notifier 随测试帧滞留到后续 GC。
                    del error
                    assert exit_code != 0
        finally:
            server.shutdown()
            thread.join()

    payload = {"msgtype": "text", "text": {"content": "PyPI consumer check"}}
    assert requests == [(path, payload) for path in codes]


def test_publish_workflow_runs_the_same_consumer_before_and_after_upload():
    workflow = (ROOT / ".github/workflows/publish.yml").read_text()
    build, publish = workflow.split("\n  publish:\n", 1)
    assert "    needs: build\n" in publish
    wheel_smoke, _ = build.split("      - name: Upload the verified distributions", 1)
    wheel_smoke = wheel_smoke.split("      - name: Verify the built wheel as an installed consumer", 1)[1]
    assert '"$RUNNER_TEMP/wecom-notifier-dist/wecom_notifier-${RELEASE_VERSION}-py3-none-any.whl"' in wheel_smoke
    after_upload = publish.split("      - name: Publish with PyPI Trusted Publishing", 1)[1]
    pypi_install, pypi_smoke = after_upload.split("      - name: Verify the published wheel as an installed consumer", 1)
    assert '--index-url https://pypi.org/simple' in pypi_install
    assert '"wecom-notifier==$RELEASE_VERSION"' in pypi_install
    for smoke in (wheel_smoke, pypi_smoke):
        assert 'cd "$RUNNER_TEMP"' in smoke
        assert 'env -u PYTHONPATH NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost' in smoke
        assert '"$GITHUB_WORKSPACE/scripts/verify_pypi_release.py" "$RELEASE_VERSION" --consumer' in smoke
