from __future__ import annotations

from app.support_report import SUPPORT_REPORT_SCHEMA, support_report_view_model


def _readiness(*, ready: bool = True):
    install_checks = {
        "install_root": True,
        "required_sources": True,
        "source_syntax": True,
        "engine_launcher": True,
        "launcher_runtime": True,
        "settings_launcher": True,
        "ibus_component": True,
        "desktop_entry": True,
        "desktop_icon": True,
        "appstream_metadata": True,
        "private_state": True,
    }
    return {
        "ready": ready,
        "blocking": [] if ready else ["microphone"],
        "checks": {
            "config": {
                "ok": True,
                "details": {
                    "errors": [],
                    "warnings": [{"message": "DO-NOT-COPY-CONFIG-MESSAGE"}],
                    "error": "",
                },
            },
            "microphone": {
                "ok": True,
                "details": {
                    "name": "DO-NOT-COPY-MICROPHONE-NAME",
                    "max_input_channels": 2,
                    "default_samplerate": 48000,
                },
            },
            "ibus": {
                "ok": True,
                "details": {
                    "active_engine": "vocotype",
                    "vocotype_active": True,
                },
            },
            "installation": {
                "ok": True,
                "details": {
                    "checks": install_checks,
                    "paths": {"install_root": "/home/private/install"},
                    "warnings": ["DO-NOT-COPY-INSTALL-WARNING"],
                },
            },
            "version": {
                "ok": True,
                "details": {
                    "runtime_version": "2.4.0-rc.1",
                    "installed_version": "2.4.0-rc.1",
                    "source_version": "",
                    "runtime_file": "/home/private/vocotype_version.py",
                },
            },
            "restart": {
                "ok": False,
                "details": {
                    "required": True,
                    "reasons": ["DO-NOT-COPY-RESTART-REASON"],
                    "path": "/home/private/restart.json",
                },
            },
            "credentials": {
                "ok": True,
                "details": {
                    "configured": True,
                    "source": "secret_file",
                    "environment_name": "DO-NOT-COPY-ENV-NAME",
                    "api_key": "DO-NOT-COPY-API-KEY",
                },
            },
        },
    }


def test_support_report_contains_only_allowlisted_operational_facts():
    model = support_report_view_model(
        _readiness(),
        {
            "desktop": "GNOME:DO-NOT-COPY-DESKTOP-SUFFIX",
            "session_type": "wayland",
            "python_version": "3.12.9",
            "python": "/home/private/.venv/bin/python",
            "ibus_processes": ["DO-NOT-COPY-PROCESS --api-key secret"],
        },
        {
            "ui": {"external_status": True, "status_style": "notification"},
            "slm": {
                "enabled": True,
                "provider": "remote",
                "endpoint": "https://private.example/v1",
                "model": "DO-NOT-COPY-MODEL",
                "glossary": ["DO-NOT-COPY-GLOSSARY"],
            },
            "assistant": {"enabled": True},
            "output": {
                "persist_history": True,
                "history_file": "/home/private/history.json",
            },
            "asr": {"hotword": "DO-NOT-COPY-HOTWORD"},
        },
        application_version="2.4.0-rc.1",
        dirty=True,
        generated_at="2026-07-29T01:00:00Z",
    )
    report = model["text"]

    assert f"safe support summary v{SUPPORT_REPORT_SCHEMA}" in report
    assert "application_version: 2.4.0-rc.1" in report
    assert "active_input_engine: vocotype" in report
    assert "desktop: GNOME" in report
    assert "session: wayland" in report
    assert "microphone_input_channels: 2" in report
    assert "microphone_default_rate: 48000" in report
    assert "settings_window_dirty: yes" in report
    assert "restart_pending: yes" in report
    assert "restart_reason_count: 1" in report
    assert "credential_source: secret_file" in report
    assert "persistent_history_enabled: yes" in report
    assert "应用图标: yes" in report

    forbidden = (
        "DO-NOT-COPY",
        "/home/private",
        "private.example",
        "api-key",
        "history.json",
        "GLOSSARY",
        "HOTWORD",
    )
    assert all(value not in report for value in forbidden)


def test_support_report_normalizes_other_engine_and_failed_install_checks():
    readiness = _readiness(ready=False)
    readiness["checks"]["ibus"]["details"] = {
        "active_engine": "xkb:us::eng",
        "vocotype_active": False,
    }
    readiness["checks"]["installation"]["ok"] = False
    readiness["checks"]["installation"]["details"]["checks"][
        "ibus_component"
    ] = False

    model = support_report_view_model(
        readiness,
        {"desktop": "unknown-custom-desktop", "session_type": "custom"},
        {},
        application_version="2.4.0-rc.1",
    )

    assert "active_input_engine: other" in model["text"]
    assert "desktop: other" in model["text"]
    assert "session: other" in model["text"]
    assert "installation_ok: no" in model["text"]
    assert "IBus 组件: no" in model["text"]
    assert "需检查项" in model["summary"]


def test_support_report_handles_untrusted_shapes_without_copying_them():
    model = support_report_view_model(
        {"ready": False, "blocking": "DO-NOT-COPY-BLOCKING", "checks": []},
        {"desktop": {"DO-NOT-COPY": True}, "python_version": object()},
        {"ui": {"status_style": "DO-NOT-COPY-STYLE"}},
        application_version="2.4.0-rc.1",
    )

    assert "blocking_count: 0" in model["text"]
    assert "desktop: other" in model["text"]
    assert "python_version: unknown" in model["text"]
    assert "status_style: other" in model["text"]
    assert "DO-NOT-COPY" not in model["text"]
