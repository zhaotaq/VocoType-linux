from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.rule_editor import (
    MAX_CORRECTION_LENGTH,
    MAX_CORRECTION_RULES,
    MAX_WORKFLOW_RULES,
    build_correction_rule,
    build_workflow_rule,
    correction_rule_view,
    split_terms,
    validate_correction_rule,
    validate_workflow_rule,
    workflow_rule_view,
)
from app.settings_app import SettingsWindow
from app.settings_manager import UserConfigStore, validate_config


class _Widget:
    def __init__(self, value=None):
        self.value = value

    def get_text(self):
        return str(self.value or "")

    def get_active(self):
        return bool(self.value)

    def get_active_id(self):
        return self.value

    def get_value(self):
        return self.value


def _settings_stub():
    stub = type("SettingsStub", (), {})()
    for name, value in {
        "hotkey_normal": "Alt+1",
        "hotkey_long": "Alt+2",
        "hotkey_submit": "Alt+3",
        "hotkey_ask": "Alt+4",
        "hotkey_translate": "Alt+5",
        "external_status": True,
        "status_style": "notification",
        "auto_stop_enabled": False,
        "auto_stop_silence": 900,
        "persist_history": False,
        "history_limit": 50,
        "slm_enabled": False,
        "slm_provider": "remote",
        "slm_endpoint": "",
        "slm_model": "",
        "slm_profile": "legacy",
        "slm_api_env": "VOCOTYPE_SLM_API_KEY",
        "slm_fallback": True,
        "assistant_enabled": False,
        "ask_requires_selection": True,
        "translation_target": "English",
        "workflows_enabled": True,
        "workflow_default_profile": "safe",
        "workflow_default_glossary": "VoCoType，IBus",
        "voice_commands_enabled": False,
        "corrections_enabled": True,
    }.items():
        setattr(stub, name, _Widget(value))
    stub.glossary_view = object()
    stub._buffer_text = lambda _view: "DeepSeek\nFunASR\n"
    stub._workflow_rules = [{"name": "Terminal", "match": {"classes": ["kitty"]}}]
    stub._workflow_rules_invalid_container = None
    stub._correction_rules = [{"from": "voco type", "to": "VoCoType"}]
    stub._correction_rules_invalid_container = None
    return stub


def test_workflow_view_accepts_legacy_aliases_and_deduplicates_terms():
    rule = {
        "name": "Terminal",
        "match": {
            "classes": ["kitty", "Alacritty", "kitty"],
            "title": "shell，project",
        },
        "prompt_profile": "code",
        "glossary": [{"term": "kubectl"}, {"surface": "VoCoType"}],
    }

    assert workflow_rule_view(rule) == {
        "name": "Terminal",
        "terms": ["kitty", "Alacritty", "shell", "project"],
        "profile": "code",
        "glossary": ["kubectl", "VoCoType"],
    }


def test_workflow_builder_preserves_unknown_and_existing_alias_fields():
    existing = {
        "name": "Old",
        "match": {"classes": ["old"], "future_match": {"mode": "exact"}},
        "prompt_profile": "chat",
        "glossary": ["old-term"],
        "future_top_level": {"version": 3},
    }

    updated = build_workflow_rule(
        existing,
        name="Terminal",
        terms="kitty，Alacritty",
        profile="code",
        glossary="kubectl; VoCoType",
    )

    assert updated["match"] == {
        "classes": ["kitty", "Alacritty"],
        "future_match": {"mode": "exact"},
    }
    assert updated["prompt_profile"] == "code"
    assert "profile" not in updated
    assert updated["glossary"] == ["kubectl", "VoCoType"]
    assert updated["future_top_level"] == {"version": 3}
    assert existing["name"] == "Old"


def test_workflow_builder_normalizes_multiple_known_match_aliases_losslessly():
    updated = build_workflow_rule(
        {
            "match": {
                "classes": ["old-class"],
                "titles": ["old-title"],
                "future_match": True,
            }
        },
        name="Browser",
        terms=["Firefox", "Chromium"],
        profile="safe",
        glossary=[],
    )

    assert updated["match"] == {
        "contains": ["Firefox", "Chromium"],
        "future_match": True,
    }


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"name": ""}, "规则名称"),
        ({"terms": ""}, "匹配关键词"),
        ({"profile": "unknown"}, "提示词模式"),
    ],
)
def test_workflow_builder_rejects_invalid_form_values(changes, message):
    values = {
        "name": "Terminal",
        "terms": "kitty",
        "profile": "code",
        "glossary": "",
    }
    values.update(changes)

    with pytest.raises(ValueError, match=message):
        build_workflow_rule(None, **values)


def test_correction_builder_preserves_aliases_and_future_fields():
    existing = {
        "source": "voco type",
        "target": "VoCoType",
        "future_mode": {"language": "zh-CN"},
    }

    updated = build_correction_rule(
        existing,
        source="type less",
        target="Typeless",
        case_sensitive=False,
        whole_word=True,
    )

    assert updated == {
        "source": "type less",
        "target": "Typeless",
        "case_sensitive": False,
        "whole_word": True,
        "future_mode": {"language": "zh-CN"},
    }
    assert correction_rule_view(updated)["target"] == "Typeless"
    assert existing["source"] == "voco type"


@pytest.mark.parametrize(
    "rule",
    [
        {"from": "", "to": "ok"},
        {"from": "same", "to": "same"},
        {"from": "x" * (MAX_CORRECTION_LENGTH + 1), "to": "ok"},
    ],
)
def test_correction_validation_rejects_noop_or_unbounded_rules(rule):
    with pytest.raises(ValueError):
        validate_correction_rule(rule)


def test_term_parser_handles_chinese_separators_and_bounds():
    assert split_terms(
        "A，B；A\nC",
        label="术语",
        maximum=3,
        maximum_length=1,
    ) == ["A", "B", "C"]
    with pytest.raises(ValueError, match="最多 2 项"):
        split_terms("A,B,C", label="术语", maximum=2, maximum_length=1)


def test_config_validation_bounds_workflows_and_accepts_aliases():
    valid_rule = {
        "match": {"process": "kitty"},
        "prompt_profile": "code",
    }
    assert validate_workflow_rule(valid_rule)["terms"] == ["kitty"]
    issues = validate_config(
        {
            "workflows": {
                "default_profile": "unknown",
                "rules": [valid_rule] * (MAX_WORKFLOW_RULES + 1),
            },
            "corrections": {
                "rules": [{"from": str(index), "to": "ok"} for index in range(MAX_CORRECTION_RULES + 1)]
            },
        }
    )
    paths = {issue.path for issue in issues if issue.level == "error"}
    assert "workflows.default_profile" in paths
    assert "workflows.rules" in paths
    assert "corrections.rules" in paths


def test_rule_update_round_trip_keeps_extension_fields(tmp_path):
    path = tmp_path / "ibus.json"
    path.write_text(
        json.dumps(
            {
                "workflows": {
                    "rules": [
                        {
                            "name": "Old",
                            "match": {"classes": ["old"], "plugin": "keep"},
                            "profile": "safe",
                            "plugin_data": {"keep": True},
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    store = UserConfigStore(str(path))
    original = store.load_effective()["workflows"]["rules"][0]
    edited = build_workflow_rule(
        original,
        name="New",
        terms="kitty",
        profile="code",
        glossary="VoCoType",
    )

    store.update({"workflows": {"rules": [edited]}})
    saved = json.loads(path.read_text(encoding="utf-8"))

    assert saved["workflows"]["rules"][0]["plugin_data"] == {"keep": True}
    assert saved["workflows"]["rules"][0]["match"]["plugin"] == "keep"


def test_settings_source_uses_visual_rule_lists_instead_of_json_textareas():
    source = (Path(__file__).resolve().parents[1] / "app/settings_app.py").read_text(
        encoding="utf-8"
    )

    assert "workflow_rules_view" not in source
    assert "correction_rules_view" not in source
    assert "_read_json_array" not in source
    assert "workflow_rule_list = Gtk.ListBox()" in source
    assert "correction_rule_list = Gtk.ListBox()" in source


def test_settings_patch_collects_visual_rule_state_without_aliasing():
    stub = _settings_stub()

    patch = SettingsWindow.collect_patch(stub)

    assert patch["workflows"] == {
        "enabled": True,
        "default_profile": "safe",
        "glossary": ["VoCoType", "IBus"],
        "rules": [{"name": "Terminal", "match": {"classes": ["kitty"]}}],
    }
    assert patch["corrections"]["rules"] == [
        {"from": "voco type", "to": "VoCoType"}
    ]
    patch["workflows"]["rules"][0]["name"] = "Changed"
    assert stub._workflow_rules[0]["name"] == "Terminal"


def test_settings_patch_preserves_invalid_legacy_rule_container_until_user_edits():
    stub = _settings_stub()
    stub._workflow_rules_invalid_container = {"legacy": "not-a-list"}
    stub._correction_rules_invalid_container = "legacy-value"

    patch = SettingsWindow.collect_patch(stub)

    assert patch["workflows"]["rules"] == {"legacy": "not-a-list"}
    assert patch["corrections"]["rules"] == "legacy-value"
