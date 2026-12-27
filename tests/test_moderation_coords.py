import pytest

from wecom_notifier.content_moderator import ContentModerator
from wecom_notifier.core.logger import get_logger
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


@pytest.mark.parametrize(
    "words, content, expected_preview",
    [
        # 删掉「X」会把两侧拼成词表里的「机密」：命中区间须用占位符替换，不能删除（#53）
        (["机密", "X"], "机X密你好", "机[敏感词]密你好"),
        (["机密", "X"], "机X密\n\n你好", "机[敏感词]密 你好"),
        # 重叠/相邻命中先合并，只留一个占位符
        (["abc", "bcd"], "XabcdY", "X[敏感词]Y"),
        (["ab", "cd"], "XabcdY", "X[敏感词]Y"),
        # 预览长度 50 截断规则不变：「机[敏感词]密」7 字 + 43 个「好」+ 省略号
        (["机密", "X"], "机X密" + "好" * 60, "机[敏感词]密" + "好" * 43 + "..."),
    ],
)
def test_block_alert_preview_masks_hit_spans_instead_of_deleting_them(
    make_moderator, words, content, expected_preview
):
    moderator = make_moderator(words)
    alert = moderator.create_block_alert(content, "msg-1")
    assert alert.endswith(f"原始内容预览: {expected_preview}")
    assert moderator.filter.detect(alert) == []


def test_block_alert_masks_whole_preview_when_final_alert_still_matches(make_moderator):
    # 词表含占位符文字「敏感词」：占位替换后的预览仍会被检出 → 整段预览换成兜底文案
    moderator = make_moderator(["机密", "X", "敏感词"])
    alert = moderator.create_block_alert("机X密你好", "msg-1")
    assert alert.endswith("原始内容预览: [内容已脱敏]")
    assert "[敏感词]" not in alert
    assert "机密" not in alert
    assert moderator.filter.detect(alert) == []


def test_block_alert_template_word_in_list_also_masks_preview(make_moderator):
    # 卡面验收词表 ['敏感','X']：固定标题「敏感内容已拦截」本身含「敏感」，整串复检必命中，
    # 同样走兜底；用户正文不再贡献任何词表词，仅固定标题保留该词。
    moderator = make_moderator(["敏感", "X"])
    alert = moderator.create_block_alert("敏X感你好", "msg-1")
    assert alert.endswith("原始内容预览: [内容已脱敏]")
    assert "敏X感" not in alert
    assert alert.count("敏感") == 1


def test_pinyin_reverse_merges_overlaps_and_masks_unchanged_spans(monkeypatch):
    words = ["8964", "SOS", "Level", "㐀", "!?", "abc", "bcd", "中国"]
    monkeypatch.setattr(SensitiveWordLoader, "load", lambda self: words)
    moderator = ContentModerator({"strategy": "pinyin_reverse", "log_sensitive_messages": False})
    logs = []
    logger = get_logger()
    sink = logger.add(lambda event: logs.append(event.record["message"]))
    try:
        output = moderator.moderate("8964 SOS Level 㐀 !? abc XabcdY 中国")
        unchanged = moderator.moderate("SOS")
    finally:
        logger.remove(sink)
    assert output == "[敏感词] [敏感词] [敏感词] [敏感词] [敏感词] cba XdcbaY gz"
    assert unchanged == "[敏感词]"
    assert moderator.filter.detect(output) == []
    assert [message for message in logs if message.startswith("Reversed")] == [
        "Reversed 3 sensitive span(s); replaced 5 fallback span(s)",
        "Reversed 0 sensitive span(s); replaced 1 fallback span(s)",
    ]


def test_pinyin_reverse_masks_overlaps_when_any_original_hit_survives(monkeypatch):
    words = ["ab", "b8964", "8964", "babc", "xyz"]
    monkeypatch.setattr(SensitiveWordLoader, "load", lambda self: words)
    moderator = ContentModerator({"strategy": "pinyin_reverse", "log_sensitive_messages": False})
    logs = []
    logger = get_logger()
    sink = logger.add(lambda event: logs.append(event.record["message"]))
    try:
        # b8964 joins ab and 8964 into one overlapping interval; ABaBC still contains ab after reversal.
        output = moderator.moderate("AB8964 ABaBC xyz")
    finally:
        logger.remove(sink)
    assert output == "[敏感词] [敏感词] zyx"
    assert moderator.filter.detect(output) == []
    assert [message for message in logs if message.startswith("Reversed")] == [
        "Reversed 1 sensitive span(s); replaced 2 fallback span(s)",
    ]
