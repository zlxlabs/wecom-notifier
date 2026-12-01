import json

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
