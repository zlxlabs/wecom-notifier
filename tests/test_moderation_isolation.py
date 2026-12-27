import json
import logging
import os
import stat
import sys
from pathlib import Path
from logging.handlers import RotatingFileHandler

import pytest
import requests

from wecom_notifier.core.exceptions import ConfigurationError
from wecom_notifier.core.logger import get_logger
from wecom_notifier.core.moderation import ContentModerator
from wecom_notifier.core.moderation.sensitive_logger import SensitiveMessageLogger
from wecom_notifier.core.moderation.word_loader import SensitiveWordLoader
from wecom_notifier.platforms.wecom.notifier import WeComNotifier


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


@pytest.mark.parametrize("module, package", [("ahocorasick", "pyahocorasick"), ("pypinyin", "pypinyin")])
def test_explicit_moderation_requires_dependencies(monkeypatch, module, package):
    monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(ConfigurationError, match=rf"Missing packages: {package}"):
        WeComNotifier(enable_content_moderation=True)


@pytest.mark.parametrize("urls", [[], [URL_A]])
def test_invalid_strategy_fails_even_without_words(tmp_path, word_sources, urls):
    with pytest.raises(ValueError, match="Unknown strategy: typo"):
        WeComNotifier(enable_content_moderation=True, moderation_config={
            "strategy": "typo", "sensitive_word_urls": urls, "cache_dir": str(tmp_path),
        })
    assert not list(tmp_path.iterdir())


def test_unavailable_words_without_cache_leave_moderation_disabled(tmp_path, word_sources):
    word_sources.clear()
    notifier = WeComNotifier(enable_content_moderation=True, moderation_config={
        "sensitive_word_urls": [URL_A], "cache_dir": str(tmp_path),
    })
    try:
        assert notifier.content_moderator.enabled is False
    finally:
        notifier.stop_all()


@pytest.mark.parametrize("header, encoding, bom", [
    ("text/plain", "utf-8", b""),
    ("text/plain", "utf-8", b"\xef\xbb\xbf"),
    ('text/plain; charset="UTF-8"', "utf-8", b"\xef\xbb\xbf"),
    ("text/plain; charset=gb18030", "gb18030", b""),
])
def test_moderator_detects_words_from_http_bytes(monkeypatch, tmp_path, header, encoding, bom):
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = header
    response.encoding = requests.utils.get_encoding_from_headers(response.headers)
    response._content = bom + "中文词\r\n".encode(encoding)
    monkeypatch.setattr(requests, "get", lambda url, timeout: response)
    moderator = ContentModerator({
        "sensitive_word_urls": [URL_A], "cache_dir": str(tmp_path), "log_sensitive_messages": False,
    })
    assert moderator.moderate("有中文词") == "有[敏感词]"


@pytest.mark.parametrize("failure", ["503", b"\xff\n", b"# comment only\n"])
def test_partial_download_preserves_complete_cache(tmp_path, word_sources, monkeypatch, failure):
    loader = SensitiveWordLoader({"cache_dir": str(tmp_path), "sensitive_word_urls": [URL_A, URL_B]})
    assert set(loader.load()) == {"word_a", "word_b"}
    cache = Path(loader.cache_file)
    original = cache.read_bytes()
    original_get = requests.get

    def get(url, *, timeout):
        response = original_get(url, timeout=timeout)
        if url == URL_A:
            response._content = b"new_word_a\n"
        elif failure == "503":
            response.status_code = 503
        else:
            response._content = failure
        return response

    monkeypatch.setattr(requests, "get", get)
    logs = []
    logger = get_logger()
    sink = logger.add(lambda event: logs.append((event.record["level"].name, event.record["message"])))
    try:
        assert set(loader.load()) == {"word_a", "word_b", "new_word_a"}
    finally:
        logger.remove(sink)
    assert cache.read_bytes() == original
    assert any(level == "WARNING" and URL_B in message for level, message in logs)
    assert not any("Successfully loaded" in message for _, message in logs)


def test_complete_download_publishes_cache_by_atomic_replace(tmp_path, word_sources, monkeypatch):
    loader = SensitiveWordLoader({"cache_dir": str(tmp_path), "sensitive_word_urls": [URL_A, URL_B]})
    assert set(loader.load()) == {"word_a", "word_b"}
    cache = Path(loader.cache_file)
    original = cache.read_bytes()
    word_sources[URL_A] = "新词\n"
    real_replace = os.replace
    published = []

    def replace(src, dst):
        assert Path(dst) == cache
        assert Path(src).parent == cache.parent and Path(src) != cache
        assert cache.read_bytes() == original
        candidate = Path(src).read_bytes()
        payload = json.loads(candidate.decode("utf-8"))
        assert set(payload["words"]) == {"新词", "word_b"}
        assert payload["word_count"] == 2 and payload["source_urls"] == [URL_A, URL_B]
        real_replace(src, dst)
        published.append(candidate)

    monkeypatch.setattr(os, "replace", replace)
    assert set(loader.load()) == {"新词", "word_b"}
    assert published == [cache.read_bytes()]
    assert list(tmp_path.iterdir()) == [cache]


def test_sensitive_log_modes_survive_two_rotations_under_common_umask(tmp_path):
    existing = tmp_path / "shared"
    existing.mkdir()
    existing.chmod(0o755)
    path = existing / "private" / "nested" / "audit.log"
    previous_umask = os.umask(0o022)
    try:
        audit = SensitiveMessageLogger(str(path), max_bytes=400, backup_count=2)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        for index in range(3):
            audit.log_sensitive_message(str(index), "敏感" * 30, ["敏感"], "block", "text")
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        os.umask(previous_umask)

    for name, message_id in (("audit.log", "2"), ("audit.log.1", "1"), ("audit.log.2", "0")):
        log = path.with_name(name)
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        assert json.loads(log.read_bytes().decode("utf-8"))["message_id"] == message_id
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.parent.parent.stat().st_mode) == 0o700
