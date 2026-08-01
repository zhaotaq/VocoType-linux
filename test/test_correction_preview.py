from __future__ import annotations

import copy

from app.correction_preview import (
    MAX_PREVIEW_OUTPUT_LENGTH,
    MAX_PREVIEW_TEXT_LENGTH,
    analyze_correction_conflicts,
    correction_preview_view_model,
)
from app.text_corrections import TextCorrectionManager


def test_preview_is_byte_for_byte_equal_to_runtime_order_and_matching():
    rules = [
        {
            "from": "vocotype",
            "to": "VoCoType",
            "case_sensitive": False,
            "whole_word": True,
        },
        {
            "from": "VoCoType",
            "to": "VoCoType™",
            "case_sensitive": True,
            "whole_word": True,
        },
    ]
    sample = "vocotype and VOCOTYPE, not vocotypes"

    model = correction_preview_view_model(sample, rules)
    runtime = TextCorrectionManager({"enabled": True, "rules": rules}).apply(sample)

    assert model["output"] == runtime.text
    assert model["output"] == "VoCoType™ and VoCoType™, not vocotypes"
    assert model["replacement_count"] == runtime.replacement_count == 4
    assert [step["rule_number"] for step in model["steps"]] == [1, 2]
    assert model["status"] == "changed"


def test_draft_replaces_selected_rule_only_in_the_ephemeral_candidate():
    rules = [
        {"from": "深度西科", "to": "旧值"},
        {"from": "voco type", "to": "VoCoType"},
    ]
    original = copy.deepcopy(rules)
    draft = {"from": "深度西科", "to": "DeepSeek"}

    model = correction_preview_view_model(
        "使用深度西科和voco type",
        rules,
        draft=draft,
        selected_index=0,
        corrections_enabled=False,
    )

    assert model["draft_status"] == "updated"
    assert model["focus_index"] == 0
    assert model["output"] == "使用DeepSeek和VoCoType"
    assert "开关关闭" in model["runtime_note"]
    assert rules == original


def test_invalid_draft_is_excluded_and_reported_without_hiding_existing_preview():
    rules = [{"from": "旧错词", "to": "正确词"}]
    model = correction_preview_view_model(
        "旧错词",
        rules,
        draft={"from": "新错词", "to": ""},
    )

    assert model["status"] == "draft_invalid"
    assert model["draft_status"] == "invalid"
    assert "不能为空" in model["draft_message"]
    assert model["output"] == "正确词"
    assert "仅模拟列表中的规则" in model["summary"]


def test_conflict_analysis_finds_competing_cascade_and_order_shadowing():
    analysis = analyze_correction_conflicts(
        [
            {"from": "type", "to": "word"},
            {"from": "voco type", "to": "VoCoType"},
            {"from": "word", "to": "term"},
            {
                "from": "TYPE",
                "to": "other",
                "case_sensitive": False,
            },
        ],
        focus_index=0,
    )
    codes = {item["code"] for item in analysis["conflicts"]}

    assert "upstream_rewrite" in codes
    assert "cascade" in codes
    assert "competing" in codes
    assert analysis["focus_conflicts"]
    assert analysis["conflict_count"] >= 3


def test_longer_source_before_shorter_source_reports_reordering_risk():
    analysis = analyze_correction_conflicts(
        [
            {"from": "voco type", "to": "VoCoType"},
            {"from": "type", "to": "word"},
        ]
    )

    assert any(
        item["code"] == "source_overlap" for item in analysis["conflicts"]
    )


def test_preview_bounds_input_and_expanding_output_before_allocation():
    too_long = correction_preview_view_model(
        "x" * (MAX_PREVIEW_TEXT_LENGTH + 1),
        [{"from": "x", "to": "y"}],
    )
    assert too_long["status"] == "too_long"
    assert too_long["output"] == ""

    expanding = correction_preview_view_model(
        "x" * 20,
        [{"from": "x", "to": "y" * 2000}],
    )
    assert expanding["status"] == "output_limit"
    assert expanding["output"] == ""
    assert str(MAX_PREVIEW_OUTPUT_LENGTH) in expanding["summary"]


def test_preview_is_local_only_and_does_not_claim_to_enable_or_save():
    model = correction_preview_view_model("错词", [], draft={"from": "错词", "to": "正确"})

    assert model["draft_status"] == "new"
    assert model["output"] == "正确"
    assert "不写入配置" in model["privacy_note"]
    assert "不访问网络" in model["privacy_note"]
    assert "不会替你打开开关" in model["runtime_note"]
