import json
import logging
from logging.handlers import RotatingFileHandler

import pytest
import requests

from wecom_notifier.core.moderation.sensitive_logger import SensitiveMessageLogger
from wecom_notifier.core.moderation.word_loader import SensitiveWordLoader


URL_A = "https://example.test/words.txt?list=a"
URL_B = "https://example.test/words.txt?list=b"


@pytest.fixture
def word_sources(monkeypatch):
    sources = {URL_A: "word_a\n", URL_B: "word_b\n"}

    def get(url, *, timeout):
        response = requests.Response()
        response.url = url
        response.status_code = 200 if url in sources else 503
        response._content = sources.get(url, "").encode("utf-8")
        return response

    monkeypatch.setattr(requests, "get", get)
    return sources


def test_sensitive_loggers_keep_writing_to_their_own_files(tmp_path):
    a_file, b_file = tmp_path / "a.log", tmp_path / "b.log"
    a = SensitiveMessageLogger(log_file=str(a_file))
    a.log_sensitive_message("a-before", "消息甲", ["甲"], "block", "text")
    b = SensitiveMessageLogger(log_file=str(b_file))
    a.log_sensitive_message("a-after", "消息甲续", ["甲"], "block", "text")
    b.log_sensitive_message("b-only", "消息乙", ["乙"], "block", "text")

    for path, expected in (
        (a_file, [("a-before", "消息甲"), ("a-after", "消息甲续")]),
        (b_file, [("b-only", "消息乙")]),
    ):
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert [(record["message_id"], record["original_content"]) for record in records] == expected


def test_same_path_loggers_rotate_like_single_instance(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    expected = [["01", "02"], ["03", "04"]]
    for name, shared in (("single.log", False), ("shared.log", True)):
        path = tmp_path / name
        a = SensitiveMessageLogger(name, max_bytes=400, backup_count=1)
        a.log_sensitive_message("01", "sensitive", ["sensitive"], "block", "text")
        a.log_sensitive_message("02", "sensitive", ["sensitive"], "block", "text")
        b = SensitiveMessageLogger(str(path), max_bytes=400, backup_count=1) if shared else a
        b.log_sensitive_message("03", "sensitive", ["sensitive"], "block", "text")
        a.log_sensitive_message("04", "sensitive", ["sensitive"], "block", "text")

        assert [
            [json.loads(line)["message_id"] for line in log.read_text(encoding="utf-8").splitlines()]
            for log in (path.with_suffix(".log.1"), path)
        ] == expected
        assert a.logger is b.logger
        assert sum(isinstance(h, RotatingFileHandler) for h in a.logger.handlers) == 1


def test_directory_symlink_loggers_share_rotation(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    path = real / "audit.log"
    a = SensitiveMessageLogger(str(path), max_bytes=400, backup_count=1)
    a.log_sensitive_message("01", "sensitive", ["sensitive"], "block", "text")
    a.log_sensitive_message("02", "sensitive", ["sensitive"], "block", "text")
    b = SensitiveMessageLogger(str(alias / path.name), max_bytes=400, backup_count=1)
    b.log_sensitive_message("03", "sensitive", ["sensitive"], "block", "text")
    a.log_sensitive_message("04", "sensitive", ["sensitive"], "block", "text")

    assert [
        [json.loads(line)["message_id"] for line in log.read_text(encoding="utf-8").splitlines()]
        for log in (path.with_suffix(".log.1"), path)
    ] == [["01", "02"], ["03", "04"]]
    assert a.logger is b.logger
    assert sum(isinstance(h, RotatingFileHandler) for h in a.logger.handlers) == 1


def test_reused_handler_reports_effective_rotation_parameters(tmp_path):
    path = str(tmp_path / "audit.log")
    SensitiveMessageLogger(path, max_bytes=4096, backup_count=5)
    second = SensitiveMessageLogger(path, max_bytes=400, backup_count=1)

    info = second.get_log_file_info()
    assert info["max_bytes"] == 4096
    assert info["backup_count"] == 5


@pytest.mark.parametrize("removed", [False, True], ids=["closed", "removed"])
def test_same_path_logger_replaces_inactive_handler(tmp_path, removed):
    path = str(tmp_path / f"audit-{removed}.log")
    a = SensitiveMessageLogger(path)
    (old_handler,) = (h for h in a.logger.handlers if isinstance(h, RotatingFileHandler))
    if removed:
        a.logger.removeHandler(old_handler)
    else:
        old_handler.close()

    b = SensitiveMessageLogger(path)
    (new_handler,) = (h for h in b.logger.handlers if isinstance(h, RotatingFileHandler))
    assert new_handler is not old_handler
    assert a.logger is b.logger
    old_handler.close()


def test_logging_disable_updates_warmed_audit_logger(tmp_path):
    path = tmp_path / "audit.log"
    audit = SensitiveMessageLogger(str(path))
    audit.log_sensitive_message("before", "sensitive", ["sensitive"], "block", "text")
    previous_disable = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        audit.log_sensitive_message("disabled", "sensitive", ["sensitive"], "block", "text")
    finally:
        logging.disable(previous_disable)
    audit.log_sensitive_message("after", "sensitive", ["sensitive"], "block", "text")

    assert [
        json.loads(line)["message_id"] for line in path.read_text(encoding="utf-8").splitlines()
    ] == ["before", "after"]


@pytest.mark.parametrize(
    "sources, same_sources, different_sources, expected_words",
    [
        ([URL_A], [URL_A], [URL_B], {"word_a"}),
        ([URL_A, URL_B], [URL_B, URL_A], [URL_B], {"word_a", "word_b"}),
    ],
)
def test_failed_download_only_reuses_cache_from_same_source(
    tmp_path, word_sources, sources, same_sources, different_sources, expected_words
):
    def load(urls):
        return SensitiveWordLoader({"cache_dir": str(tmp_path), "sensitive_word_urls": urls}).load()

    assert set(load(sources)) == expected_words
    word_sources.clear()  # A 和 B 都返回 HTTP 503。

    assert set(load(same_sources)) == expected_words
    assert load(different_sources) == []


def test_distinct_sources_keep_separate_cache_files(tmp_path, word_sources):
    a = SensitiveWordLoader({"cache_dir": str(tmp_path), "sensitive_word_urls": [URL_A]})
    b = SensitiveWordLoader({"cache_dir": str(tmp_path), "sensitive_word_urls": [URL_B]})
    assert a.load() == ["word_a"]
    assert b.load() == ["word_b"]

    files = list(tmp_path.iterdir())
    assert len(files) == 2
    payloads = [json.loads(path.read_text(encoding="utf-8")) for path in files]
    assert {tuple(payload["source_urls"]): payload["words"] for payload in payloads} == {
        (URL_A,): ["word_a"],
        (URL_B,): ["word_b"],
    }
