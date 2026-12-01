import pytest

from wecom_notifier.content_moderator import ContentModerator
from wecom_notifier.sensitive_word_loader import SensitiveWordLoader


@pytest.fixture
def make_moderator(monkeypatch):
    def make(words):
        monkeypatch.setattr(SensitiveWordLoader, "load", lambda self: words)
        return ContentModerator({"strategy": "replace", "log_sensitive_messages": False})

    return make


@pytest.mark.parametrize(
    "words, content, expected",
    [
        (["abc", "bcd"], "XabcdY", "X[敏感词]Y"),
        (["abcdefghij", "cdefghijK"], "XabcdefghijKEEP", "X[敏感词]EEP"),
        (["ABC", "B", "CD", "EF"], "XaBcDeFY", "X[敏感词][敏感词]Y"),
    ],
)
def test_replace_merges_overlaps_but_keeps_adjacent_hits_separate(make_moderator, words, content, expected):
    assert make_moderator(words).moderate(content) == expected


def test_replace_uses_original_coordinates_after_lowercase_expansion(make_moderator):
    moderator = make_moderator(["badword"])
    assert moderator.moderate("XbAdWoRdY") == "X[敏感词]Y"
    assert moderator.moderate("XİCLEANtailY") == "XİCLEANtailY"
    assert moderator.moderate("İ" * 3 + "BADwordTAIL") == "İ" * 3 + "[敏感词]TAIL"


def test_replace_maps_expanding_words_and_merges_multiple_spans(make_moderator):
    moderator = make_moderator(["İBc", "bCD", "ef", "Ghi"])
    assert moderator.moderate("Lİ İBCd/i\u0307BCd-İeFgHI!İ") == (
        "Lİ [敏感词]/[敏感词]-İ[敏感词][敏感词]!İ"
    )
