import os
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from loguru import logger

from test_wecom_sender_deadline import webhook
from wecom_notifier.platforms.wecom import sender as transport
from wecom_notifier.platforms.wecom.sender import RetryConfig, Sender

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("existing", [None, "/existing"])
def test_worker_inherits_runtime_sys_path(tmp_path, webhook, existing):
    url, host, path, received = webhook
    url = url.replace("localhost", "127.0.0.1")
    env = dict(os.environ, no_proxy="127.0.0.1")
    env.pop("PYTHONPATH", None)
    if existing is not None:
        env["PYTHONPATH"] = existing
    expected = os.pathsep.join(filter(None, (str(REPO_ROOT), existing)))
    with socket.socket() as unreachable:
        unreachable.bind(("127.0.0.1", 0))  # 保留端口但不监听，避免端口争抢。
        refused = f"http://127.0.0.1:{unreachable.getsockname()[1]}/"
        script = f'''
import os, subprocess, sys
assert os.environ.get("PYTHONPATH") == {existing!r}
sys.path.insert(0, {str(REPO_ROOT)!r})
from wecom_notifier.platforms.wecom.sender import RetryConfig, Sender

popen = subprocess.Popen

def checked_popen(argv, **kwargs):
    assert argv[1:3] == ["-m", "wecom_notifier.platforms.wecom._http_worker"]
    assert kwargs["env"]["PYTHONPATH"] == {expected!r}
    return popen(argv, **kwargs)

subprocess.Popen = checked_popen
sender = Sender(RetryConfig(max_retries=0), timeout=5)
try:
    assert sender.send_text({url!r}, "from sys.path") == (True, None)
    assert sender.send_text({refused!r}, "refused") == (False, "Connection failed")
finally:
    sender.close()
'''
        run = subprocess.run(
            [sys.executable, "-c", script], cwd=tmp_path, env=env,
            capture_output=True, text=True, timeout=15,
        )
    assert run.returncode == 0, run.stderr
    assert received == [(host.replace("localhost", "127.0.0.1"), path, {
        "msgtype": "text", "text": {"content": "from sys.path"},
    })]


@pytest.mark.parametrize("site_kind", ["site-packages", "user-site"])
@pytest.mark.parametrize("existing", [None, "/existing"])
def test_worker_keeps_default_site_order(monkeypatch, site_kind, existing):
    if site_kind == "user-site":
        site_parent = transport.site.getusersitepackages()
    else:
        site_parent = transport.site.getsitepackages()[0]
    module_file = Path(site_parent) / "wecom_notifier" / "platforms" / "wecom" / "sender.py"
    monkeypatch.setattr(transport, "__file__", str(module_file))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    if existing is not None:
        monkeypatch.setenv("PYTHONPATH", existing)
    assert transport._worker_environment().get("PYTHONPATH") == existing


@pytest.mark.parametrize("reuse", [False, True])
def test_worker_eof_logs_real_traceback_tail(monkeypatch, reuse):
    url = "http://127.0.0.1:1/webhook?key=local-fake-secret"
    script = rf'''
import sys, traceback
sys.stdin.buffer.readline()
if {reuse!r}:
    print("x" * 8192, file=sys.stderr)
    print("RuntimeWarning: stale worker warning", file=sys.stderr, flush=True)
    print("[200, 0, null]", flush=True)
    sys.stdin.buffer.readline()
try:
    if {reuse!r}:
        raise ImportError("cannot load from " + {url!r})
    import wcn_missing_traceback_probe
except ImportError:
    traceback.print_exc()
    print("\n \t", file=sys.stderr)
    sys.exit(1)
'''
    popen = subprocess.Popen
    capture = Mock(wraps=transport.tempfile.TemporaryFile())
    monkeypatch.setattr(transport.tempfile, "TemporaryFile", lambda: capture)
    launches = []

    def launch(argv, **kwargs):
        launches.append(argv)
        return popen([argv[0], "-c", script], **kwargs)

    monkeypatch.setattr(transport.subprocess, "Popen", launch)
    messages = []
    sink = logger.add(messages.append, format="{message}", level="ERROR")
    sender = Sender(RetryConfig(max_retries=0), timeout=5)
    try:
        if reuse:
            assert sender.send_text(url, "warm") == (True, None)
        result = sender.send_text(url, "no reply")
    finally:
        sender.close()
        logger.remove(sink)
    assert len(launches) == 1
    assert result == (False, "Unexpected error (EOFError)")
    capture.read.assert_called_once_with(4096)
    [detail] = [message for message in messages if "WORKER-STDERR-LASTLINE" in message]
    expected = "ImportError" if reuse else "ModuleNotFoundError: No module named 'wcn_missing_traceback_probe'"
    assert detail.strip().endswith(": " + expected)
    assert all("Traceback" not in message and "stale worker warning" not in message for message in messages)
    assert all("127.0.0.1" not in message and "local-fake-secret" not in message for message in messages)


def test_readonly_tempfile_still_sends(monkeypatch, webhook):
    url, host, path, received = webhook
    popen = subprocess.Popen
    stderr_args = []

    def readonly():
        raise OSError(30, "Read-only file system")

    def launch(argv, **kwargs):
        stderr_args.append(kwargs["stderr"])
        return popen(argv, **kwargs)

    monkeypatch.setattr(transport.tempfile, "TemporaryFile", readonly)
    monkeypatch.setattr(transport.subprocess, "Popen", launch)
    sender = Sender(RetryConfig(max_retries=0), timeout=5)
    try:
        assert sender.send_text(url, "readonly") == (True, None)
    finally:
        sender.close()
    assert stderr_args == [subprocess.DEVNULL]
    assert received == [(host, path, {"msgtype": "text", "text": {"content": "readonly"}})]
