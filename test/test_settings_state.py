from __future__ import annotations

from pathlib import Path

from app.settings_app import SettingsWindow
from app.settings_state import (
    SettingsChangeTracker,
    content_revision,
    editor_state_fingerprint,
)


def test_fingerprint_is_stable_across_mapping_order():
    assert editor_state_fingerprint({"b": 2, "a": [1, 3]}) == editor_state_fingerprint(
        {"a": [1, 3], "b": 2}
    )


def test_content_revision_distinguishes_missing_empty_and_changed_files():
    assert content_revision(None) == "missing"
    assert content_revision(b"") != content_revision(None)
    assert content_revision(b"one") == content_revision(b"one")
    assert content_revision(b"one") != content_revision(b"two")


def test_tracker_detects_changes_and_reverts_to_clean():
    tracker = SettingsChangeTracker()
    baseline = {"config": {"enabled": False}, "audio": {"device": ""}}
    tracker.reset(baseline)

    assert tracker.is_dirty(baseline) is False
    assert tracker.is_dirty({"config": {"enabled": True}, "audio": {"device": ""}})
    assert tracker.is_dirty(baseline) is False


def test_tracker_keeps_staged_rule_forms_dirty_until_applied_or_discarded():
    tracker = SettingsChangeTracker()
    state = {"config": {}, "audio": {}}
    tracker.reset(state)

    tracker.mark_workflow_draft()
    tracker.mark_correction_draft()
    assert tracker.pending_drafts() == ("workflow", "correction")
    assert tracker.dirty_reasons(state) == (
        "workflow_draft",
        "correction_draft",
    )

    tracker.clear_workflow_draft()
    assert tracker.pending_drafts() == ("correction",)
    tracker.reset(state)
    assert tracker.pending_drafts() == ()
    assert tracker.is_dirty(state) is False


def test_invalid_live_state_is_always_dirty():
    tracker = SettingsChangeTracker()
    tracker.reset({"config": {}})

    assert tracker.is_dirty(None, state_valid=False)
    assert tracker.dirty_reasons(None, state_valid=False) == ("settings",)


class _PageStack:
    def __init__(self):
        self.page_name = None

    def set_visible_child_name(self, page_name):
        self.page_name = page_name


def test_pending_rule_drafts_are_applied_before_global_actions():
    stub = type("DraftStub", (), {})()
    stub._change_tracker = SettingsChangeTracker(
        baseline_fingerprint="baseline",
        workflow_draft=True,
        correction_draft=True,
    )
    stub.page_stack = _PageStack()
    stub._show_settings_page = lambda page_name: SettingsWindow._show_settings_page(
        stub, page_name
    )
    applied = []

    def save_workflow():
        applied.append("workflow")
        stub._change_tracker.clear_workflow_draft()
        return True

    def save_correction():
        applied.append("correction")
        stub._change_tracker.clear_correction_draft()
        return True

    stub.save_workflow_rule = save_workflow
    stub.save_correction_rule = save_correction

    assert SettingsWindow._apply_pending_rule_drafts(stub)
    assert applied == ["workflow", "correction"]
    assert stub._change_tracker.pending_drafts() == ()


def test_invalid_pending_draft_stops_global_action_and_opens_rule_page():
    stub = type("DraftStub", (), {})()
    stub._change_tracker = SettingsChangeTracker(
        baseline_fingerprint="baseline",
        workflow_draft=True,
        correction_draft=True,
    )
    stub.page_stack = _PageStack()
    stub._show_settings_page = lambda page_name: SettingsWindow._show_settings_page(
        stub, page_name
    )
    stub.save_workflow_rule = lambda: False
    stub.save_correction_rule = lambda: (_ for _ in ()).throw(
        AssertionError("correction must not run after workflow failure")
    )

    assert not SettingsWindow._apply_pending_rule_drafts(stub)
    assert stub.page_stack.page_name == "automation"


def test_settings_page_navigation_uses_stable_names():
    stub = type("NavigationStub", (), {"page_stack": _PageStack()})()

    assert SettingsWindow._show_settings_page(stub, "history")
    assert stub.page_stack.page_name == "history"
    assert not SettingsWindow._show_settings_page(stub, "missing")
    assert stub.page_stack.page_name == "history"


def test_settings_window_wires_unsaved_change_guards():
    source = (Path(__file__).resolve().parents[1] / "app/settings_app.py").read_text(
        encoding="utf-8"
    )

    assert 'self.connect("delete-event", self._on_delete_event)' in source
    assert "def request_reload" in source
    assert "不保存并关闭" in source
    assert "保存并关闭" in source
    assert "_apply_pending_rule_drafts" in source
    assert "Gtk.StackSidebar()" in source
    assert "Gtk.Notebook()" not in source
    assert "set_current_page(" not in source
