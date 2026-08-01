from __future__ import annotations

from app.about_view import about_view_model
from app.desktop_identity import APPLICATION_ID


def test_about_model_reports_aligned_versions_without_paths():
    model = about_view_model(
        {
            "state": "current",
            "runtime_version": "2.4.0-rc.1",
            "installed_version": "2.4.0-rc.1",
            "source_version": "",
            "runtime_file": "/home/private/runtime.py",
            "installed_file": "/home/private/installed.py",
        },
        application_version="2.4.0-rc.1",
    )

    assert model["state"] == "current"
    assert model["level"] == "success"
    assert "版本已对齐" in model["title"]
    assert [row["value"] for row in model["rows"]] == [
        "2.4.0-rc.1",
        "2.4.0-rc.1",
        "2.4.0-rc.1",
        "未指定",
    ]
    assert f"application_id: {APPLICATION_ID}" in model["copy_text"]
    assert "/home/private" not in model["copy_text"]
    assert "不会联网" in model["privacy_note"]


def test_about_model_explains_mismatch_without_claiming_an_update():
    model = about_view_model(
        {
            "state": "runtime_mismatch",
            "runtime_version": "2.4.0-rc.1",
            "installed_version": "2.3.7",
        },
        application_version="2.4.0-rc.1",
    )

    assert model["level"] == "warning"
    assert "不一致" in model["title"]
    assert "候选源码" in model["detail"]
    assert "自动更新" not in model["detail"]
    assert "settings_runtime_version: 2.4.0-rc.1" in model["copy_text"]
    assert "installed_version: 2.3.7" in model["copy_text"]


def test_about_model_makes_candidate_state_explicitly_read_only():
    model = about_view_model(
        {
            "state": "update_available",
            "runtime_version": "2.3.7",
            "installed_version": "2.3.7",
            "source_version": "2.4.0-rc.1",
        },
        application_version="2.3.7",
    )

    assert model["level"] == "info"
    assert "候选源码" in model["title"]
    assert "不会自动下载、安装或重启" in model["detail"]
    assert model["rows"][-1]["value"] == "2.4.0-rc.1"


def test_about_model_rejects_untrusted_version_text():
    model = about_view_model(
        {
            "state": "unexpected-private-state",
            "runtime_version": "DO-NOT-COPY-RUNTIME",
            "installed_version": "/home/private/version",
            "source_version": "secret value",
        },
        application_version="not a version",
    )

    assert model["state"] == "unknown"
    assert all("DO-NOT-COPY" not in row["value"] for row in model["rows"])
    assert "/home/private" not in model["copy_text"]
    assert "secret value" not in model["copy_text"]
    assert "version_state: unknown" in model["copy_text"]


def test_about_external_links_are_allowlisted_and_only_open_on_explicit_call(
    monkeypatch,
):
    from app import settings_app

    opened = []
    statuses = []
    monkeypatch.setattr(
        settings_app.Gtk,
        "show_uri_on_window",
        lambda _window, uri, _time: opened.append(uri),
    )
    stub = type(
        "AboutLinkStub",
        (),
        {"_set_status": lambda _self, message, error=False: statuses.append((message, error))},
    )()

    settings_app.SettingsWindow.open_about_external_link(
        stub,
        "https://malicious.invalid/private",
        "未知链接",
    )
    assert opened == []
    assert statuses[-1][1] is True

    settings_app.SettingsWindow.open_about_external_link(
        stub,
        settings_app.PROJECT_HOMEPAGE,
        "项目主页",
    )
    assert opened == [settings_app.PROJECT_HOMEPAGE]
    assert statuses[-1][1] is False
