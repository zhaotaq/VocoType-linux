from __future__ import annotations

from app.correction_capture import correction_capture_view_model
from app.rule_editor import MAX_CORRECTION_LENGTH, MAX_CORRECTION_RULES


def test_empty_trial_selection_cannot_create_a_correction():
    model = correction_capture_view_model("  ", [])

    assert model["status"] == "empty"
    assert model["can_continue"] is False
    assert model["action"] == "none"
    assert "先" in model["message"] and "选中" in model["message"]


def test_new_selection_only_stages_an_explicit_draft():
    model = correction_capture_view_model("  voco type  ", [])

    assert model["status"] == "ready"
    assert model["source"] == "voco type"
    assert model["action"] == "stage_new"
    assert model["can_continue"] is True
    assert model["requires_draft_confirmation"] is False
    assert "表单" in model["message"]
    assert "不自动写入" in model["privacy_note"]
    assert "不自动启用" in model["privacy_note"]


def test_existing_selection_opens_the_existing_rule_instead_of_duplicating_it():
    model = correction_capture_view_model(
        "voco type",
        [
            {"from": "other", "to": "其他"},
            {"source": "voco type", "target": "VoCoType"},
        ],
    )

    assert model["status"] == "existing"
    assert model["action"] == "open_existing"
    assert model["existing_index"] == 1
    assert model["button_label"] == "打开已有纠错"


def test_existing_draft_requires_confirmation_before_cross_page_replacement():
    new_model = correction_capture_view_model(
        "错词",
        [],
        draft_present=True,
    )
    existing_model = correction_capture_view_model(
        "已有",
        [{"from": "已有", "to": "正确"}],
        draft_present=True,
    )

    assert new_model["requires_draft_confirmation"] is True
    assert existing_model["requires_draft_confirmation"] is True


def test_overlong_selection_and_full_rule_list_are_blocked_before_staging():
    overlong = correction_capture_view_model(
        "x" * (MAX_CORRECTION_LENGTH + 1),
        [],
    )
    full = correction_capture_view_model(
        "new-error",
        [
            {"from": f"wrong-{index}", "to": f"right-{index}"}
            for index in range(MAX_CORRECTION_RULES)
        ],
    )

    assert overlong["status"] == "too_long"
    assert overlong["source_length"] == MAX_CORRECTION_LENGTH + 1
    assert overlong["can_continue"] is False
    assert str(MAX_CORRECTION_LENGTH) in overlong["message"]
    assert full["status"] == "full"
    assert full["can_continue"] is False
    assert str(MAX_CORRECTION_RULES) in full["message"]


def test_existing_rule_can_still_be_opened_when_the_list_is_full():
    rules = [
        {"from": f"wrong-{index}", "to": f"right-{index}"}
        for index in range(MAX_CORRECTION_RULES)
    ]

    model = correction_capture_view_model("wrong-99", rules)

    assert model["status"] == "existing"
    assert model["can_continue"] is True
    assert model["existing_index"] == 99
