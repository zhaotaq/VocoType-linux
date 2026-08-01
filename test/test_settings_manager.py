from __future__ import annotations

import json
import stat

import pytest

from app.settings_manager import (
    UserConfigStore,
    credential_status,
    migrate_inline_api_key,
    redact_config,
    runtime_diagnostics,
    validate_config,
)


def test_atomic_update_preserves_unknown_keys_and_secret(tmp_path):
    path = tmp_path / "ibus.json"
    path.write_text(
        json.dumps(
            {
                "custom_future_section": {"value": 7},
                "slm": {"enabled": True, "api_key": "secret-value"},
            }
        ),
        encoding="utf-8",
    )
    store = UserConfigStore(str(path))
    updated = store.update({"assistant": {"enabled": True}})

    assert updated["custom_future_section"] == {"value": 7}
    assert updated["slm"]["api_key"] == "secret-value"
    assert updated["assistant"]["enabled"] is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.with_suffix(".json.bak").exists()


def test_validation_rejects_duplicate_active_hotkeys():
    issues = validate_config(
        {
            "slm": {"enabled": True},
            "assistant": {"enabled": True},
            "hotkeys": {"ibus_ask_toggle": "Alt+3"},
        }
    )
    assert any(item.level == "error" and "相同快捷键" in item.message for item in issues)


def test_typing_assistant_requires_slm_to_be_enabled():
    issues = validate_config(
        {
            "slm": {"enabled": False},
            "typing_assistant": {"enabled": True},
        }
    )
    assert any(
        item.level == "error" and item.path == "typing_assistant.enabled"
        for item in issues
    )


def test_validation_bounds_personal_correction_rules():
    too_many = [{"from": str(index), "to": "ok"} for index in range(101)]
    issues = validate_config({"corrections": {"rules": too_many}})
    assert any(item.path == "corrections.rules" and "100" in item.message for item in issues)

    issues = validate_config(
        {"corrections": {"rules": [{"from": "x" * 2001, "to": "ok"}]}}
    )
    assert any("2000" in item.message for item in issues)


def test_validation_bounds_auto_stop_endpoint_settings():
    issues = validate_config(
        {
            "vad": {
                "auto_stop_silence_ms": 200,
                "auto_stop_max_recording_ms": 999,
                "start_threshold": 0.01,
                "stop_threshold": 0.02,
            }
        }
    )
    paths = {item.path for item in issues if item.level == "error"}
    assert "vad.auto_stop_silence_ms" in paths
    assert "vad.auto_stop_max_recording_ms" in paths
    assert "vad.start_threshold" in paths


def test_validation_warns_when_configured_hotword_is_not_effective():
    issues = validate_config({"asr": {"hotword": "PrivateTerm"}})
    warnings = [item for item in issues if item.path == "asr.hotword"]
    assert any(item.level == "warning" and "不会应用" in item.message for item in warnings)
    assert all("PrivateTerm" not in item.message for item in warnings)

    issues = validate_config({"asr": {"hotword": "x" * 8001}})
    assert any(item.level == "error" and "8000" in item.message for item in issues)


def test_validation_requires_slm_for_assistant():
    issues = validate_config({"assistant": {"enabled": True}})
    assert any(item.path == "assistant.enabled" and item.level == "error" for item in issues)


def test_zero_config_defaults_are_internally_valid():
    issues = validate_config({})
    assert all(item.level != "error" for item in issues), [item.to_dict() for item in issues]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("persist_history", "yes"),
        ("max_history", 0),
        ("max_history", True),
        ("persistent_history_limit", 1001),
        ("persistent_history_limit", 50.5),
        ("persistent_history_limit", "not-a-number"),
        ("history_file", ""),
        ("history_file", "bad\x00path"),
    ],
)
def test_validation_rejects_unsafe_history_settings(field, value):
    issues = validate_config({"output": {field: value}})

    assert any(
        item.path == f"output.{field}" and item.level == "error"
        for item in issues
    )


def test_validation_keeps_legacy_numeric_history_limits_compatible():
    issues = validate_config(
        {"output": {"max_history": "5", "persistent_history_limit": "50"}}
    )

    assert all(
        item.path not in {"output.max_history", "output.persistent_history_limit"}
        for item in issues
    )


@pytest.mark.parametrize("value", [0, 5, "2", 2.5, True, None])
def test_validation_rejects_invalid_remote_request_capacity(value):
    issues = validate_config({"slm": {"remote_max_inflight": value}})
    assert any(
        item.path == "slm.remote_max_inflight" and item.level == "error"
        for item in issues
    )


@pytest.mark.parametrize("value", [1, 2, 4])
def test_validation_accepts_bounded_remote_request_capacity(value):
    issues = validate_config({"slm": {"remote_max_inflight": value}})
    assert all(item.path != "slm.remote_max_inflight" for item in issues)


def test_plaintext_key_is_warning_and_redacted():
    config = {"slm": {"api_key": "secret-value"}}
    issues = validate_config(config)
    assert any(item.path == "slm.api_key" and item.level == "warning" for item in issues)
    assert redact_config(config)["slm"]["api_key"] == "***"


def test_redaction_covers_nested_future_credentials():
    config = {
        "plugin": {
            "headers": {"Authorization": "Bearer secret"},
            "accounts": [{"token": "nested-secret", "name": "primary"}],
        }
    }
    redacted = redact_config(config)
    assert redacted["plugin"]["headers"]["Authorization"] == "***"
    assert redacted["plugin"]["accounts"][0]["token"] == "***"
    assert redacted["plugin"]["accounts"][0]["name"] == "primary"


def test_inline_key_migration_scrubs_config_and_backup(tmp_path):
    config_path = tmp_path / "ibus.json"
    secret_path = tmp_path / "private" / "secrets.json"
    config_path.write_text(
        json.dumps(
            {
                "slm": {
                    "enabled": True,
                    "api_key_env": "VOCOTYPE_TEST_MISSING_KEY",
                    "api_key": "migrate-me",
                }
            }
        ),
        encoding="utf-8",
    )

    result = migrate_inline_api_key(str(config_path), str(secret_path))
    current = json.loads(config_path.read_text(encoding="utf-8"))
    backup = json.loads(config_path.with_suffix(".json.bak").read_text(encoding="utf-8"))
    secrets = json.loads(secret_path.read_text(encoding="utf-8"))

    assert result.migrated is True
    assert "api_key" not in current["slm"]
    assert "api_key" not in backup["slm"]
    assert secrets["slm_api_key"] == "migrate-me"
    assert stat.S_IMODE(secret_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_path.with_suffix(".json.bak").stat().st_mode) == 0o600
    assert credential_status(current)["source"] == "secret_file"


def test_inline_key_migration_honors_configured_secret_path(tmp_path):
    config_path = tmp_path / "ibus.json"
    configured_secret = tmp_path / "custom" / "credentials.json"
    config_path.write_text(
        json.dumps(
            {
                "slm": {
                    "enabled": True,
                    "api_key_file": str(configured_secret),
                    "api_key": "migrate-me",
                }
            }
        ),
        encoding="utf-8",
    )

    result = migrate_inline_api_key(str(config_path))
    assert result.migrated is True
    assert result.secret_path == str(configured_secret)
    assert configured_secret.exists()


def test_runtime_diagnostics_redacts_credential_shaped_arguments(monkeypatch):
    class _Result:
        stdout = "123 python --api-key super-secret --token=another-secret\n"

    monkeypatch.setattr(
        "app.settings_manager.subprocess.run",
        lambda *args, **kwargs: _Result(),
    )
    diagnostics = runtime_diagnostics()
    line = diagnostics["ibus_processes"][0]
    assert "super-secret" not in line
    assert "another-secret" not in line
    assert "<redacted>" in line


def test_runtime_diagnostics_exposes_only_safe_effective_ui_flags(tmp_path):
    config = tmp_path / "ibus.json"
    config.write_text(
        json.dumps(
            {
                "ui": {"status_style": "auto", "external_status": False},
                "slm": {"enabled": True},
            }
        ),
        encoding="utf-8",
    )

    diagnostics = runtime_diagnostics(str(config))

    assert diagnostics["status_style"] == "auto"
    assert diagnostics["external_status"] is False
    assert diagnostics["slm_enabled"] is True
    assert "api_key" not in diagnostics


def test_config_preview_reports_redacted_changes_without_writing(tmp_path):
    path = tmp_path / "ibus.json"
    store = UserConfigStore(str(path))
    store.save(
        {
            "ui": {"status_style": "notification"},
            "slm": {"enabled": True},
        }
    )
    preview = store.preview(
        {
            "ui": {"status_style": "overlay"},
            "slm": {"api_key": "secret-value"},
        }
    )
    assert preview["changes"]
    assert any(item["path"] == "ui.status_style" for item in preview["changes"])
    assert "secret-value" not in json.dumps(preview)
    assert json.loads(path.read_text(encoding="utf-8"))["ui"]["status_style"] == "notification"


def test_config_backup_and_rollback_preserve_pre_rollback_copy(tmp_path):
    path = tmp_path / "ibus.json"
    store = UserConfigStore(str(path))
    store.save(
        {
            "ui": {"status_style": "notification"},
            "slm": {"enabled": True},
        }
    )
    store.backup()
    store.save(
        {
            "ui": {"status_style": "overlay"},
            "slm": {"enabled": True},
        }
    )
    preserved = store.rollback()
    assert json.loads(path.read_text(encoding="utf-8"))["ui"]["status_style"] == "notification"
    assert json.loads(preserved.read_text(encoding="utf-8"))["ui"]["status_style"] == "overlay"
    assert store.backup_path.stat().st_mode & 0o777 == 0o600


def test_config_export_omits_credentials_and_is_private(tmp_path):
    source = tmp_path / "ibus.json"
    destination = tmp_path / "export.json"
    store = UserConfigStore(str(source))
    store.save(
        {
            "slm": {
                "enabled": True,
                "api_key": "secret-value",
                "api_key_file": "/private/secrets.json",
            },
            "future_plugin": {"token": "future-secret", "name": "kept"},
            "ui": {"status_style": "notification"},
        }
    )
    store.export(str(destination))
    exported = json.loads(destination.read_text(encoding="utf-8"))
    assert "api_key" not in exported["slm"]
    assert "api_key_file" not in exported["slm"]
    assert "token" not in exported["future_plugin"]
    assert exported["future_plugin"]["name"] == "kept"
    assert destination.stat().st_mode & 0o777 == 0o600


def test_config_import_preview_and_apply_preserve_existing_secret(tmp_path):
    current_path = tmp_path / "ibus.json"
    import_path = tmp_path / "incoming.json"
    store = UserConfigStore(str(current_path))
    store.save(
        {
            "slm": {"enabled": True, "api_key": "keep-me"},
            "ui": {"status_style": "notification"},
        }
    )
    import_path.write_text(
        json.dumps(
            {
                "slm": {"enabled": True, "api_key": "do-not-import"},
                "ui": {"status_style": "overlay"},
            }
        ),
        encoding="utf-8",
    )
    preview = store.preview_import(str(import_path))
    assert any(item["path"] == "ui.status_style" for item in preview["changes"])
    assert "do-not-import" not in json.dumps(preview)
    store.apply_import(str(import_path))
    imported = json.loads(current_path.read_text(encoding="utf-8"))
    assert imported["slm"]["api_key"] == "keep-me"
    assert imported["ui"]["status_style"] == "overlay"


def test_config_import_rejects_file_changed_after_preview(tmp_path):
    current_path = tmp_path / "ibus.json"
    import_path = tmp_path / "incoming.json"
    store = UserConfigStore(str(current_path))
    store.save({"slm": {"enabled": True}, "ui": {"status_style": "notification"}})
    import_path.write_text(
        json.dumps({"slm": {"enabled": True}, "ui": {"status_style": "overlay"}}),
        encoding="utf-8",
    )
    preview = store.preview_import(str(import_path))
    import_path.write_text(
        json.dumps({"slm": {"enabled": True}, "ui": {"status_style": "auto"}}),
        encoding="utf-8",
    )

    try:
        store.apply_import(
            str(import_path),
            expected_fingerprint=preview["fingerprint"],
        )
    except ValueError as exc:
        assert "发生了变化" in str(exc)
    else:
        raise AssertionError("changed import source should have been rejected")

    current = json.loads(current_path.read_text(encoding="utf-8"))
    assert current["ui"]["status_style"] == "notification"
