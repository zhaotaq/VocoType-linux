from __future__ import annotations

from app.typing_assistant import (
    TypingAssistantSettings,
    is_acceptable_correction,
    is_sentence_closing_commit,
    normalize_correction_candidate,
    sentence_window_before_cursor,
)


def test_settings_are_disabled_and_bounded_by_default():
    settings = TypingAssistantSettings.from_mapping({})
    assert settings.enabled is False
    assert settings.mode == "suggest"
    assert settings.idle_ms == 900

    bounded = TypingAssistantSettings.from_mapping(
        {"enabled": True, "idle_ms": 1, "max_chars": 999999, "mode": "unknown"}
    )
    assert bounded.enabled is True
    assert bounded.idle_ms == 150
    assert bounded.max_chars == 2000
    assert bounded.mode == "suggest"

    legacy_automatic = TypingAssistantSettings.from_mapping({"mode": "automatic"})
    assert legacy_automatic.mode == "suggest"


def test_extracts_sentence_ending_in_punctuation_with_context():
    text = "上一句没问题。这个输入法九是不好用。  "
    window = sentence_window_before_cursor(
        text,
        len(text),
        max_chars=240,
        max_context_chars=20,
    )
    assert window is not None
    assert window.text == "这个输入法九是不好用。"
    assert window.context_before.endswith("上一句没问题。")
    assert window.end == len(text) - 2


def test_extracts_unfinished_sentence_and_clamps_length():
    window = sentence_window_before_cursor(
        "前文。abcdefghij",
        13,
        max_chars=5,
        max_context_chars=4,
    )
    assert window is not None
    assert window.text == "fghij"
    assert len(window.text) == 5


def test_sentence_closing_commit_recognizes_chinese_punctuation():
    assert is_sentence_closing_commit("。") is True
    assert is_sentence_closing_commit("问题？  ") is True
    assert is_sentence_closing_commit("就是") is False


def test_accepts_small_homophone_corrections():
    assert is_acceptable_correction("九是", "就是", max_chars=240) is True
    assert is_acceptable_correction("错别子", "错别字", max_chars=240) is True


def test_rejects_answers_wrappers_and_unrelated_rewrites():
    assert is_acceptable_correction("一加一等于几？", "二。", max_chars=240) is False
    assert is_acceptable_correction("九是", "修正后：就是", max_chars=240) is False
    assert normalize_correction_candidate("```\n就是\n```") == ""
    assert is_acceptable_correction(
        "你觉得这个方案可以吗？",
        "你觉得这个方案可以吗？可以，这个方案很好。",
        max_chars=240,
    ) is False


def test_preserves_technical_tokens_and_single_line_shape():
    source = "运行 Python3 /tmp/demo.py 版本 2.4.0。"
    assert is_acceptable_correction(
        source,
        "运行 Python3 /tmp/demo.py，版本 2.4.0。",
        max_chars=240,
    ) is True
    assert is_acceptable_correction(
        source,
        "运行 Python /tmp/demo.py，版本 2.4。",
        max_chars=240,
    ) is False
    assert is_acceptable_correction("错别子", "错别字\n下一句", max_chars=240) is False


def test_preserves_dates_amounts_and_repeated_numbers():
    assert is_acceptable_correction(
        "今天转账1000元。", "今天转账100元。", max_chars=240
    ) is False
    assert is_acceptable_correction(
        "会议时间是7月29日。", "会议时间是7月28日。", max_chars=240
    ) is False
    assert is_acceptable_correction(
        "第2组有2人。", "第2组有3人。", max_chars=240
    ) is False
