import io
import os
import subprocess
import sys
from pathlib import Path

from loguru import logger as loguru_logger

from wecom_notifier.platforms.wecom import sender
from wecom_notifier.platforms.wecom.sender import RetryConfig, Sender

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_worker_inherits_runtime_sys_path_without_pythonpath(tmp_path):
    """父进程只用 sys.path.insert 引入源码树时，子进程仍能导入同一份代码。"""
    script = tmp_path / "syspath_only.py"
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "from wecom_notifier.platforms.wecom.sender import RetryConfig, Sender\n"
        "sender = Sender(RetryConfig(max_retries=0), timeout=3)\n"
        "result = sender.send_text('http://127.0.0.1:1/x', 'hi')\n"
        "sender.close()\n"
        "print(repr(result))\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    run = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "(False, 'Connection failed')"


def test_worker_environment_prepends_package_parent(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/existing")
    env = sender._worker_environment()
    assert env["PYTHONPATH"].split(os.pathsep) == [str(REPO_ROOT), "/existing"]


def test_worker_startup_failure_logs_stderr_first_line(monkeypatch):
    class FakeProcess:
        def __init__(self):
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(b"")
            self.killed = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            return 0

    def fake_popen(*args, **kwargs):
        kwargs["stderr"].write(
            b"ModuleNotFoundError: No module named 'wecom_notifier'\n"
            b"Traceback (most recent call last):\n"
        )
        return FakeProcess()

    monkeypatch.setattr(sender.subprocess, "Popen", fake_popen)
    messages = []
    sink_id = loguru_logger.add(lambda message: messages.append(str(message)), level="ERROR")
    try:
        result = Sender(RetryConfig(max_retries=0), timeout=3).send_text("http://127.0.0.1:1/x", "hi")
    finally:
        loguru_logger.remove(sink_id)
    assert result == (False, "Unexpected error (EOFError)")
    assert any("ModuleNotFoundError" in message for message in messages)
