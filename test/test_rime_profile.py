from __future__ import annotations

from pathlib import Path

import yaml

from app.rime_profile import (
    DEFAULT_GRAMMAR_MODEL,
    apply_managed_patch,
    managed_patch,
    resolve_rime_profile,
)


def test_canonical_profile_is_one_source_for_data_and_schema(tmp_path):
    canonical = tmp_path / ".config/ibus/rime"
    legacy = tmp_path / ".config/vocotype/rime"
    canonical.mkdir(parents=True)
    legacy.mkdir(parents=True)
    (canonical / "user.yaml").write_text(
        "var:\n  previously_selected_schema: rime_ice\n",
        encoding="utf-8",
    )
    (legacy / "user.yaml").write_text(
        "var:\n  previously_selected_schema: luna_pinyin\n",
        encoding="utf-8",
    )

    profile = resolve_rime_profile({}, home=tmp_path, shared_candidates=[])

    assert profile.user_data_dir == canonical
    assert profile.schema == "rime_ice"
    assert profile.source == "canonical"


def test_legacy_profile_is_only_used_when_canonical_is_absent(tmp_path):
    legacy = tmp_path / ".config/vocotype/rime"
    legacy.mkdir(parents=True)
    (legacy / "user.yaml").write_text(
        "var:\n  previously_selected_schema: luna_pinyin_simp\n",
        encoding="utf-8",
    )

    profile = resolve_rime_profile({}, home=tmp_path, shared_candidates=[])

    assert profile.user_data_dir == legacy
    assert profile.schema == "luna_pinyin_simp"
    assert profile.source == "legacy_fallback"


def test_explicit_missing_directory_does_not_silently_merge_legacy(tmp_path):
    legacy = tmp_path / ".config/vocotype/rime"
    legacy.mkdir(parents=True)

    profile = resolve_rime_profile(
        {"rime": {"user_data_dir": "~/.config/vocotype-managed/rime"}},
        home=tmp_path,
        shared_candidates=[],
    )

    assert profile.user_data_dir == tmp_path / ".config/vocotype-managed/rime"
    assert profile.source == "configured"


def test_learning_patch_is_enabled_without_requiring_grammar_model(tmp_path):
    user = tmp_path / "rime"
    user.mkdir()
    profile = resolve_rime_profile(
        {
            "rime": {
                "user_data_dir": str(user),
                "grammar": {"enabled": True},
            }
        },
        home=tmp_path,
        shared_candidates=[],
    )

    patch = managed_patch(profile)

    assert patch["translator/enable_user_dict"] is True
    assert patch["translator/enable_sentence"] is True
    assert "grammar" not in patch
    assert profile.grammar_model_path == user / DEFAULT_GRAMMAR_MODEL


def test_official_wanxiang_patch_is_added_only_when_model_exists(tmp_path):
    user = tmp_path / "rime"
    user.mkdir()
    (user / DEFAULT_GRAMMAR_MODEL).write_bytes(b"candidate-only-model")
    profile = resolve_rime_profile(
        {
            "rime": {
                "user_data_dir": str(user),
                "grammar": {"enabled": True},
            }
        },
        home=tmp_path,
        shared_candidates=[],
    )

    patch = managed_patch(profile)

    assert patch["grammar"]["language"] == "wanxiang-lts-zh-hans"
    assert patch["grammar"]["collocation_max_length"] == 6
    assert patch["translator/contextual_suggestions"] is False
    assert patch["translator/max_homophones"] == 8


def test_staged_patch_preserves_existing_user_bindings(tmp_path):
    user = tmp_path / "rime"
    user.mkdir()
    custom = user / "rime_ice.custom.yaml"
    custom.write_text(
        "patch:\n"
        "  key_binder/bindings:\n"
        "    - {accept: Tab, send: Shift+Right, when: composing}\n",
        encoding="utf-8",
    )
    profile = resolve_rime_profile(
        {"rime": {"user_data_dir": str(user)}},
        home=tmp_path,
        shared_candidates=[],
    )

    assert apply_managed_patch(custom, profile) is True
    merged = yaml.safe_load(custom.read_text(encoding="utf-8"))

    assert merged["patch"]["key_binder/bindings"][0]["accept"] == "Tab"
    assert merged["patch"]["translator/enable_user_dict"] is True
    assert merged["patch"]["translator/enable_sentence"] is True
    assert apply_managed_patch(custom, profile) is False
