import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
from collections import deque
from urllib.error import HTTPError, URLError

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


def test_publish_workflow_passes_version_and_artifact_directory(tmp_path):
    workflow = (ROOT / ".github/workflows/publish.yml").read_text()
    publish = workflow.split("\n  publish:\n", 1)[1]
    checkout = publish.index("      - name: Check out the PyPI verifier")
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
