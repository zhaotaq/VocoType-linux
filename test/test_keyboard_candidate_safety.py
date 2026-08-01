from types import SimpleNamespace
from unittest.mock import patch

import gi

gi.require_version("IBus", "1.0")
from gi.repository import IBus

from app.typing_assistant import PendingTypingSuggestion
from ibus.engine import SurroundingSnapshot, VoCoTypeEngine


def test_rime_selection_mapping_uses_display_cursor_and_schema_select_keys():
    engine = SimpleNamespace(
        _rime_display_order=(2, 0, 1),
        _rime_display_cursor=0,
        _rime_select_keys="asdf",
    )

    assert VoCoTypeEngine._map_rime_selection_key(engine, IBus.KEY_space) == ord("d")
    assert VoCoTypeEngine._map_rime_selection_key(engine, ord("a")) == ord("d")
    assert VoCoTypeEngine._map_rime_selection_key(engine, ord("s")) == ord("a")

    engine._rime_display_cursor = 1
    assert VoCoTypeEngine._map_rime_selection_key(engine, IBus.KEY_space) == IBus.KEY_space


def test_rime_reordered_cursor_moves_in_display_order():
    updates = []
    context = object()
    engine = SimpleNamespace(
        _rime_display_order=(2, 0, 1),
        _rime_display_cursor=0,
        _rime_session=SimpleNamespace(get_context=lambda: context),
        _update_rime_ui=lambda value: updates.append(value),
    )

    assert VoCoTypeEngine._move_rime_display_cursor(engine, IBus.KEY_Down) is True
    assert engine._rime_display_cursor == 1
    assert updates == [context]
    assert VoCoTypeEngine._move_rime_display_cursor(engine, IBus.KEY_Up) is True
    assert engine._rime_display_cursor == 0


def test_private_and_hidden_input_hints_block_typing_ai():
    engine = SimpleNamespace(
        _input_purpose=IBus.InputPurpose.FREE_FORM,
        _input_hints=IBus.InputHints.PRIVATE,
        _typing_assistant_settings=SimpleNamespace(skip_terminal=True),
    )
    assert VoCoTypeEngine._typing_input_is_sensitive(engine) is True
    engine._input_hints = IBus.InputHints.HIDDEN_TEXT
    assert VoCoTypeEngine._typing_input_is_sensitive(engine) is True
    engine._input_hints = 0
    assert VoCoTypeEngine._typing_input_is_sensitive(engine) is False


def test_non_adjacent_edit_key_clears_previous_rime_context():
    resets = []
    engine = SimpleNamespace(
        _rime_previous_commit="错别",
        _rime_display_order=(),
        _rime_select_keys="1234567890",
        _reset_rime_context=lambda: resets.append(True),
    )
    VoCoTypeEngine._maybe_reset_rime_context_for_key(engine, ord("z"), 0)
    assert resets == []
    VoCoTypeEngine._maybe_reset_rime_context_for_key(engine, IBus.KEY_Left, 0)
    assert resets == [True]


class _TypingApplyEngine:
    _apply_typing_suggestion = VoCoTypeEngine._apply_typing_suggestion

    def __init__(self, pending):
        self._typing_pending = pending
        self._typing_generation = pending.generation
        self._focus_generation = pending.focus_generation
        self.events = []
        self._last_internal_edit_text = None
        self._last_text_change_source = "none"

    def _is_engine_active(self):
        return True

    def _capture_surrounding_snapshot(self):
        pending = self._typing_pending
        return (
            SurroundingSnapshot(
                text=pending.full_text,
                cursor_pos=pending.cursor,
                anchor_pos=pending.cursor,
                selected_text="",
            ),
            "",
        )

    def _clear_auxiliary_text(self):
        return False

    def delete_surrounding_text(self, offset, length):
        self.events.append(("delete", offset, length))

    def commit_text(self, text):
        self.events.append(("commit", text.get_text()))

    def _push_undo_state(self, text):
        self.events.append(("undo", text))

    def _reset_rime_context(self):
        self.events.append(("reset-rime",))

    def _update_auxiliary_status(self, text):
        self.events.append(("status", text))

    def _cancel_typing_assistant(self, clear_ui=True):
        self.events.append(("cancel", clear_ui))


def test_tab_accept_replaces_in_one_callback_without_delete_only_window():
    original = "这个输入法九是不好用。"
    replacement = "这个输入法就是不好用。"
    pending = PendingTypingSuggestion(
        generation=3,
        focus_generation=7,
        full_text=original,
        cursor=len(original),
        start=0,
        end=len(original),
        original=original,
        replacement=replacement,
    )
    engine = _TypingApplyEngine(pending)

    with patch("ibus.engine.GLib.timeout_add", return_value=1):
        assert engine._apply_typing_suggestion() is True

    assert engine.events[0] == ("delete", -len(original), len(original))
    assert engine.events[1] == ("commit", pending.replacement)
    assert ("reset-rime",) in engine.events
    assert engine._last_internal_edit_text == pending.replacement
