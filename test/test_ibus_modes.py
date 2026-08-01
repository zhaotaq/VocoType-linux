from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

import gi

gi.require_version("IBus", "1.0")
gi.require_version("GLib", "2.0")
from gi.repository import GLib, IBus

from app.config import DEFAULT_CONFIG
from app.audio_utils import resolve_input_device, resolve_system_input_device
from app.dictation_history import DictationHistory
from app.voice_session import VoiceSessionController
from ibus.engine import SurroundingSnapshot, VoCoTypeEngine
from ibus.status_indicator import RecordingStatusIndicator
from ibus.status_overlay import StatusOverlay
from ibus.status_overlay_service import OverlayService


class _FakeResult:
    def __init__(self, notification_id: int):
        self.notification_id = notification_id

    def unpack(self):
        return (self.notification_id,)


class _FakeNotificationProxy:
    def __init__(self):
        self.calls = []

    def call_sync(self, method, parameters, flags, timeout, cancellable):
        self.calls.append((method, parameters.unpack()))
        return _FakeResult(41)


class _FakeStatusIndicator:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeSubmitEngine:
    _KEYCODE_HINTS = VoCoTypeEngine._KEYCODE_HINTS
    _keycode_for_keyval = VoCoTypeEngine._keycode_for_keyval

    def __init__(self, active: bool):
        self.active = active
        self._focus_generation = 7
        self.events = []
        self.errors = []
        self.hints = []
        self._status_indicator = _FakeStatusIndicator()

    def _is_engine_active(self):
        return self.active

    def forward_key_event(self, keyval, keycode, state):
        self.events.append((keyval, keycode, state))

    def _show_nonintrusive_error(self, message, timeout_ms=2000):
        self.errors.append((message, timeout_ms))

    def _show_hint(self, message, timeout_ms=1600):
        self.hints.append((message, timeout_ms))
        return False


class _FakeHotkeyDispatchEngine:
    _voice_hotkey_matches = VoCoTypeEngine._voice_hotkey_matches
    _modifier_held = staticmethod(VoCoTypeEngine._modifier_held)
    _is_ibus_switch_hotkey = VoCoTypeEngine._is_ibus_switch_hotkey
    VOICE_HOTKEY_MODIFIERS = VoCoTypeEngine.VOICE_HOTKEY_MODIFIERS
    VOICE_TOGGLE_RELEASE_SUPPRESS_SEC = VoCoTypeEngine.VOICE_TOGGLE_RELEASE_SUPPRESS_SEC
    PTT_KEYVAL = VoCoTypeEngine.PTT_KEYVAL
    PTT_FALLBACK_KEYCODE = VoCoTypeEngine.PTT_FALLBACK_KEYCODE
    SURROUNDING_PROBE_CTRL_MASK = VoCoTypeEngine.SURROUNDING_PROBE_CTRL_MASK

    def __init__(self):
        parse = lambda spec: VoCoTypeEngine._parse_voice_hotkey(VoCoTypeEngine, spec)
        self._normal_record_hotkey = parse("Alt+1")
        self._long_record_hotkey = parse("Alt+2")
        self._submit_record_hotkey = parse("Alt+3")
        self._ask_record_hotkey = parse("Alt+4")
        self._translate_record_hotkey = parse("Alt+5")
        hotkeys = (
            self._normal_record_hotkey,
            self._long_record_hotkey,
            self._submit_record_hotkey,
            self._ask_record_hotkey,
            self._translate_record_hotkey,
        )
        self._voice_toggle_keyvals = tuple(
            sorted({value for hotkey in hotkeys for value in hotkey.keyvals})
        )
        self._voice_toggle_modifier_keyvals = tuple(
            sorted({value for hotkey in hotkeys for value in hotkey.modifier_keyvals})
        )
        self._is_recording = False
        self._recording_by_toggle = False
        self._assistant_enabled = True
        self._suppress_voice_toggle_release_until = 0.0
        self._pressed_voice_toggle_keyvals = set()
        self.calls = []

    def _start_recording(self, **kwargs):
        self.calls.append(("start", kwargs))
        self._is_recording = True

    def _start_voice_assistant_recording(self, mode):
        self.calls.append(("assistant", mode))
        self._is_recording = True
        return True

    def _stop_and_transcribe(self):
        self.calls.append(("stop",))
        self._is_recording = False

    def _forward_key_to_rime(self, *args):
        self.calls.append(("rime",))
        return False


class _FakeHistoryEditEngine:
    _normalize_voice_command = staticmethod(VoCoTypeEngine._normalize_voice_command)
    _apply_direct_edit_command = VoCoTypeEngine._apply_direct_edit_command

    def __init__(self):
        self._dictation_history = DictationHistory(5)


class _FakeCommitEngine:
    _commit_text = VoCoTypeEngine._commit_text

    def __init__(self):
        self._has_focus = True
        self._dictation_history = DictationHistory(5)
        self._last_text_change_source = ""
        self._last_internal_edit_text = None
        self.committed = []

    def _clear_preedit(self):
        return False

    def commit_text(self, value):
        self.committed.append(value)

    def _show_hint(self, *_args):
        return False


class _FakeAssistantEngine:
    _assistant_focus_matches = VoCoTypeEngine._assistant_focus_matches
    _replace_assistant_result = VoCoTypeEngine._replace_assistant_result
    _preserve_assistant_result_after_focus_change = (
        VoCoTypeEngine._preserve_assistant_result_after_focus_change
    )

    def __init__(self, active=True, generation=4):
        self.active = active
        self._focus_generation = generation
        self.replacements = []
        self.copied = []
        self.errors = []
        self._status_indicator = _FakeStatusIndicator()

    def _is_engine_active(self):
        return self.active

    def _replace_surrounding_text(self, *args):
        self.replacements.append(args)
        return False

    def _copy_to_clipboard(self, text):
        self.copied.append(text)
        return True

    def _show_nonintrusive_error(self, message, timeout_ms=2000):
        self.errors.append((message, timeout_ms))
        return False


class _FakeLifecycleEngine:
    _CAPABILITY_FLAGS = VoCoTypeEngine._CAPABILITY_FLAGS
    _format_capabilities = VoCoTypeEngine._format_capabilities
    _get_surrounding_debug_context = VoCoTypeEngine._get_surrounding_debug_context
    _build_lifecycle_context = VoCoTypeEngine._build_lifecycle_context

    def __init__(self):
        self._object_path = "/org/freedesktop/IBus/Engine/vocotype/test"
        self._engine_enabled = True
        self._has_focus = True
        self._is_recording = False
        self._recording_long_mode = False
        self._recording_edit_mode = False
        self._client_capabilities = int(IBus.Capabilite.SURROUNDING_TEXT)
        self._rime_available = True
        self._rime_enabled = True
        self._rime_session = object()

    def _is_engine_active(self):
        return True

    def _supports_surrounding_text(self):
        return True

    def _capture_surrounding_snapshot(self):
        return (
            SurroundingSnapshot(
                text="前文秘密。当前秘密。",
                cursor_pos=10,
                anchor_pos=8,
                selected_text="秘密",
            ),
            "",
        )

    def _extract_sentence_window(self, text, cursor):
        return "当前秘密", "前文秘密"

    def _get_active_window_context(self):
        raise AssertionError("lifecycle logging must not collect window context")


class IBusModeTests(unittest.TestCase):
    def test_shutdown_invalidates_inflight_shared_asr_initialization(self):
        started = threading.Event()
        release = threading.Event()
        cleaned = threading.Event()

        class FakeServer:
            def initialize(self):
                started.set()
                release.wait(1.0)
                return {"success": True}

            def cleanup(self):
                cleaned.set()

        cls = VoCoTypeEngine
        with cls._shared_asr_lock:
            saved = (
                cls._shared_asr_server,
                cls._shared_asr_initializing,
                cls._shared_asr_ready,
                cls._shared_asr_init_error,
                cls._shared_asr_generation,
            )
            cls._shared_asr_server = None
            cls._shared_asr_initializing = False
            cls._shared_asr_ready = threading.Event()
            cls._shared_asr_init_error = None
            cls._shared_asr_generation = 0
        try:
            with patch("app.funasr_server.FunASRServer", FakeServer):
                engine = cls.__new__(cls)
                self.assertFalse(cls._ensure_asr_ready(engine))
                self.assertTrue(started.wait(1.0))
                cls.shutdown_shared_asr()
                release.set()
                deadline = time.time() + 1.0
                while not cleaned.is_set() and time.time() < deadline:
                    time.sleep(0.01)
                self.assertTrue(cleaned.is_set())
                with cls._shared_asr_lock:
                    self.assertIsNone(cls._shared_asr_server)
                    self.assertFalse(cls._shared_asr_ready.is_set())
        finally:
            cls.shutdown_shared_asr()
            with cls._shared_asr_lock:
                (
                    cls._shared_asr_server,
                    cls._shared_asr_initializing,
                    cls._shared_asr_ready,
                    cls._shared_asr_init_error,
                    cls._shared_asr_generation,
                ) = saved

    def test_capture_thread_timeout_is_retained_until_it_exits(self):
        engine = VoCoTypeEngine.__new__(VoCoTypeEngine)
        engine._stop_event = threading.Event()
        capture_stop_event = threading.Event()
        engine._capture_stop_event = capture_stop_event
        engine._stream = None
        thread = threading.Thread(target=lambda: time.sleep(0.25), daemon=True)
        engine._capture_thread = thread
        thread.start()

        stopped = VoCoTypeEngine._stop_audio_capture(engine, timeout=0.05)

        self.assertFalse(stopped)
        self.assertIs(engine._capture_thread, thread)
        self.assertTrue(capture_stop_event.is_set())
        thread.join(timeout=1.0)
        self.assertTrue(VoCoTypeEngine._stop_audio_capture(engine, timeout=0.1))
        self.assertIsNone(engine._capture_thread)
        self.assertIsNone(engine._capture_stop_event)

    def test_capture_stop_wakes_queue_wait_without_polling_delay(self):
        engine = VoCoTypeEngine.__new__(VoCoTypeEngine)
        engine._stop_event = threading.Event()
        engine._capture_stop_event = threading.Event()
        engine._stream = None
        engine._audio_queue = queue.Queue()

        def wait_for_wakeup():
            engine._audio_queue.get(timeout=1.0)

        thread = threading.Thread(target=wait_for_wakeup, daemon=True)
        engine._capture_thread = thread
        thread.start()
        started = time.perf_counter()
        self.assertTrue(VoCoTypeEngine._stop_audio_capture(engine, timeout=0.5))
        self.assertLess(time.perf_counter() - started, 0.1)

    def test_old_session_cannot_release_new_session_slm_worker(self):
        class FakePolisher:
            def __init__(self):
                self.calls = 0

            def release(self):
                self.calls += 1

        engine = VoCoTypeEngine.__new__(VoCoTypeEngine)
        engine._voice_session_id = 8
        engine._slm_polisher = FakePolisher()

        VoCoTypeEngine._release_slm_for_session(engine, 7)
        self.assertEqual(engine._slm_polisher.calls, 0)
        VoCoTypeEngine._release_slm_for_session(engine, 8)
        self.assertEqual(engine._slm_polisher.calls, 1)

    def test_audio_device_resolution_honors_portaudio_default(self):
        class FakeSoundDevice:
            default = SimpleNamespace(device=[10, 10])

            @staticmethod
            def query_devices(device=None):
                devices = {
                    0: {"name": "wrong-first-device", "max_input_channels": 2},
                    10: {"name": "system-microphone", "max_input_channels": 2},
                }
                if device is None:
                    return list(devices.values())
                return devices[int(device)]

        self.assertEqual(
            VoCoTypeEngine._resolve_input_device(
                VoCoTypeEngine.__new__(VoCoTypeEngine), FakeSoundDevice
            ),
            10,
        )

    def test_missing_saved_microphone_uses_system_default_without_rewriting_it(self):
        class FakeSoundDevice:
            default = SimpleNamespace(device=[10, 10])

            @staticmethod
            def query_devices(device=None, kind=None):
                if device == "Disconnected Bluetooth Mic":
                    raise ValueError("device disappeared")
                devices = {
                    0: {"name": "HDMI", "max_input_channels": 0},
                    10: {
                        "name": "Laptop Microphone",
                        "max_input_channels": 2,
                        "default_samplerate": 48000,
                    },
                }
                if device is None:
                    return list(devices.values())
                return devices[int(device)]

            @staticmethod
            def query_hostapis():
                return []

        engine = VoCoTypeEngine.__new__(VoCoTypeEngine)
        with patch("ibus.engine.AUDIO_DEVICE", "Disconnected Bluetooth Mic"):
            selected = VoCoTypeEngine._resolve_input_device(engine, FakeSoundDevice)

        self.assertEqual(selected, 10)
        self.assertTrue(engine._input_device_decision.fallback_used)
        self.assertEqual(engine._input_device_decision.status, "system_default")
        self.assertIn("保存的选择没有改变", engine._input_device_decision.message)

    def test_stream_start_failure_retries_another_ibus_microphone(self):
        class FakeStream:
            def __init__(self, device, callback):
                self.device = device
                self.callback = callback
                self.stopped = False
                self.closed = False

            def start(self):
                if self.device == 0:
                    raise RuntimeError("primary cannot start")
                frame = np.full((320, 1), 1000, dtype=np.int16)
                self.callback(frame, len(frame), None, None)

            def stop(self):
                self.stopped = True

            def close(self):
                self.closed = True

        class FakeSoundDevice:
            default = SimpleNamespace(device=[1, 9])
            streams = []
            devices = [
                {
                    "name": "Configured USB Microphone",
                    "max_input_channels": 1,
                    "default_samplerate": 16000,
                },
                {
                    "name": "Laptop Microphone",
                    "max_input_channels": 1,
                    "default_samplerate": 16000,
                },
            ]

            @classmethod
            def query_devices(cls, device=None, kind=None):
                if device is None:
                    return cls.devices
                return cls.devices[int(device)]

            @staticmethod
            def query_hostapis():
                return []

            @staticmethod
            def check_input_settings(**_kwargs):
                return None

            @classmethod
            def InputStream(cls, *, device, callback, **_kwargs):
                stream = FakeStream(device, callback)
                cls.streams.append(stream)
                return stream

        engine = VoCoTypeEngine.__new__(VoCoTypeEngine)
        engine._audio_preflight_timeout_ms = 50
        engine._audio_queue = queue.Queue()
        decision = resolve_input_device(FakeSoundDevice, 0)
        received = []

        with patch("ibus.engine.CONFIGURED_SAMPLE_RATE", 16000):
            stream, rate, name, selected = (
                VoCoTypeEngine._open_input_stream_with_fallback(
                    engine,
                    FakeSoundDevice,
                    decision,
                    lambda data, *_args: received.append(data),
                )
            )
        try:
            self.assertEqual(stream.device, 1)
            self.assertEqual(rate, 16000)
            self.assertEqual(name, "Laptop Microphone")
            self.assertTrue(selected.fallback_used)
            self.assertEqual(selected.status, "runtime_fallback")
            self.assertIn("保存的设备选择没有改变", selected.message)
            self.assertEqual(len(received), 1)
            self.assertTrue(FakeSoundDevice.streams[0].closed)
        finally:
            stream.stop()
            stream.close()

    def test_audio_device_resolution_prefers_jack_default_when_alsa_is_generic(self):
        class FakeSoundDevice:
            default = SimpleNamespace(device=[10, 10])

            @staticmethod
            def query_devices(device=None):
                devices = {
                    10: {"name": "default", "max_input_channels": 128},
                    11: {"name": "Desktop microphone", "max_input_channels": 2},
                }
                return devices[int(device)]

            @staticmethod
            def query_hostapis():
                return [
                    {"name": "ALSA", "default_input_device": 10},
                    {"name": "JACK Audio Connection Kit", "default_input_device": 11},
                ]

        self.assertEqual(resolve_system_input_device(FakeSoundDevice), 11)

    def test_microphone_preflight_validates_input_channel_and_sample_rate(self):
        class FakeSoundDevice:
            @staticmethod
            def query_devices(device=None, kind=None):
                return {"name": "USB Microphone", "max_input_channels": 1}

            @staticmethod
            def check_input_settings(**kwargs):
                self.assertEqual(kwargs["samplerate"], 44100)
                self.assertEqual(kwargs["channels"], 1)

        engine = VoCoTypeEngine.__new__(VoCoTypeEngine)
        self.assertEqual(
            VoCoTypeEngine._preflight_input_device(engine, FakeSoundDevice, 7, 44100),
            "USB Microphone",
        )

    def test_microphone_preflight_rejects_output_only_device(self):
        class FakeSoundDevice:
            @staticmethod
            def query_devices(device=None, kind=None):
                return {"name": "HDMI Output", "max_input_channels": 0}

        engine = VoCoTypeEngine.__new__(VoCoTypeEngine)
        with self.assertRaisesRegex(RuntimeError, "没有可用的麦克风"):
            VoCoTypeEngine._preflight_input_device(engine, FakeSoundDevice, 7, 44100)

    def test_silent_audio_is_rejected_before_asr(self):
        silent = np.zeros(16000, dtype=np.int16)
        self.assertEqual(VoCoTypeEngine._audio_has_signal(silent), (False, 0.0, 0))

    def test_late_voice_session_callback_is_ignored(self):
        engine = VoCoTypeEngine.__new__(VoCoTypeEngine)
        engine._voice_session_id = 9
        called = []

        self.assertFalse(
            VoCoTypeEngine._run_voice_session_callback(
                engine,
                8,
                lambda: called.append("stale"),
            )
        )
        self.assertEqual(called, [])
        self.assertEqual(
            VoCoTypeEngine._run_voice_session_callback(
                engine,
                9,
                lambda: called.append("current") or False,
            ),
            False,
        )
        self.assertEqual(called, ["current"])

    def test_voice_session_controller_idle_state_rejects_late_callback(self):
        engine = VoCoTypeEngine.__new__(VoCoTypeEngine)
        controller = VoiceSessionController()
        state = controller.start("ask", 4)
        controller.transition(state.session_id, "idle")
        engine._voice_session_controller = controller
        engine._voice_session_id = state.session_id
        called = []

        self.assertFalse(
            VoCoTypeEngine._run_voice_session_callback(
                engine,
                state.session_id,
                lambda: called.append("stale"),
            )
        )
        self.assertEqual(called, [])

    def test_voice_session_controller_supersedes_previous_recording(self):
        controller = VoiceSessionController()
        first = controller.start("long", 3)
        self.assertEqual((first.session_id, first.mode, first.phase), (1, "long", "recording"))
        processing = controller.transition(first.session_id, "processing")
        self.assertEqual(processing.sequence, 1)

        second = controller.start("submit", 4)
        self.assertEqual(second.session_id, 2)
        self.assertFalse(controller.is_current(first.session_id))
        self.assertIsNone(controller.transition(first.session_id, "success"))
        self.assertEqual(controller.transition(second.session_id, "success").phase, "success")
        controller.transition(second.session_id, "idle")
        self.assertFalse(controller.is_current(second.session_id))

    def test_voice_session_controller_normalizes_modes_and_phases(self):
        controller = VoiceSessionController()
        state = controller.start("unknown-mode", 0)
        self.assertEqual(state.mode, "normal")
        controller.transition(state.session_id, "not-a-phase")
        self.assertEqual(controller.state.phase, "processing")
        self.assertEqual(
            controller.phase_for_summary("✨ 正在润色长句"),
            "processing",
        )

    def test_quiet_but_real_audio_is_not_rejected_by_peak(self):
        sample = np.zeros(16000, dtype=np.int16)
        sample[100] = 40
        has_signal, rms, peak = VoCoTypeEngine._audio_has_signal(sample)
        self.assertTrue(has_signal)
        self.assertEqual(peak, 40)
        self.assertGreater(rms, 0.0)

    def test_default_submit_hotkey(self):
        self.assertEqual(DEFAULT_CONFIG["hotkeys"]["ibus_submit_toggle"], "Alt+3")

    def test_alt3_hotkey_parses(self):
        hotkey = VoCoTypeEngine._parse_voice_hotkey(VoCoTypeEngine, "Alt+3")
        self.assertIsNotNone(hotkey)
        self.assertEqual(hotkey.modifiers, ("alt",))
        self.assertEqual(hotkey.keyvals, (int(IBus.KEY_3),))

    def test_all_alt_number_modes_dispatch_and_toggle(self):
        alt_mask = int(IBus.ModifierType.MOD1_MASK)
        release_mask = int(IBus.ModifierType.RELEASE_MASK)
        for digit in range(1, 6):
            engine = _FakeHotkeyDispatchEngine()
            keyval = int(getattr(IBus, f"KEY_{digit}"))
            self.assertTrue(
                VoCoTypeEngine.do_process_key_event(engine, keyval, 0, alt_mask)
            )
            self.assertTrue(
                VoCoTypeEngine.do_process_key_event(
                    engine, keyval, 0, alt_mask | release_mask
                )
            )
            self.assertTrue(
                VoCoTypeEngine.do_process_key_event(engine, keyval, 0, alt_mask)
            )
            self.assertEqual(engine.calls[-1][0], "stop")
            if digit <= 3:
                self.assertEqual(engine.calls[0][0], "start")
            else:
                self.assertEqual(engine.calls[0][0], "assistant")

    def test_assistant_modes_keep_stable_hotkeys_and_are_explicitly_enabled(self):
        self.assertFalse(DEFAULT_CONFIG["assistant"]["enabled"])
        self.assertFalse(DEFAULT_CONFIG["assistant"]["ask_requires_selection"])
        self.assertEqual(DEFAULT_CONFIG["hotkeys"]["ibus_ask_toggle"], "Alt+4")
        self.assertEqual(DEFAULT_CONFIG["hotkeys"]["ibus_translate_toggle"], "Alt+5")

    def test_direct_ask_uses_spoken_question_as_source(self):
        source, instruction, replace_selection = VoCoTypeEngine._prepare_ask_request(
            "Linux 上怎么查看磁盘空间？",
            None,
        )
        self.assertEqual(source, "Linux 上怎么查看磁盘空间？")
        self.assertIn("直接回答", instruction)
        self.assertFalse(replace_selection)

    def test_selection_ask_uses_spoken_text_as_instruction(self):
        snapshot = SurroundingSnapshot(
            text="请把旧句子改短一点",
            cursor_pos=6,
            anchor_pos=2,
            selected_text="旧句子改",
        )
        source, instruction, replace_selection = VoCoTypeEngine._prepare_ask_request(
            "改得更自然",
            snapshot,
        )
        self.assertEqual(source, "旧句子改")
        self.assertEqual(instruction, "改得更自然")
        self.assertTrue(replace_selection)

    def test_translation_target_can_be_spoken_for_selection(self):
        self.assertEqual(
            VoCoTypeEngine._parse_translation_target("请翻译成简体中文"),
            "简体中文",
        )
        self.assertEqual(
            VoCoTypeEngine._parse_translation_target("translate to English"),
            "English",
        )
        self.assertEqual(VoCoTypeEngine._parse_translation_target("翻译这段话"), "")

    def test_auto_submit_sends_return_press_and_release(self):
        engine = _FakeSubmitEngine(active=True)
        result = VoCoTypeEngine._send_auto_submit_enter(engine, 7)

        self.assertFalse(result)
        self.assertEqual(len(engine.events), 2)
        self.assertEqual(engine.events[0], (int(IBus.KEY_Return), 28, 0))
        self.assertTrue(engine.events[1][2] & int(IBus.ModifierType.RELEASE_MASK))
        self.assertFalse(engine._status_indicator.closed)
        self.assertEqual(engine.errors, [])
        self.assertEqual(engine.hints, [("文字已输入并发送", 900)])

    def test_auto_submit_is_cancelled_after_focus_change(self):
        engine = _FakeSubmitEngine(active=False)
        result = VoCoTypeEngine._send_auto_submit_enter(engine, 7)

        self.assertFalse(result)
        self.assertEqual(engine.events, [])
        self.assertEqual(len(engine.errors), 1)

    def test_auto_submit_is_cancelled_after_focus_generation_changes(self):
        engine = _FakeSubmitEngine(active=True)
        result = VoCoTypeEngine._send_auto_submit_enter(engine, 6)

        self.assertFalse(result)
        self.assertEqual(engine.events, [])
        self.assertEqual(len(engine.errors), 1)

    def test_external_status_replaces_and_closes_one_notification(self):
        proxy = _FakeNotificationProxy()
        indicator = RecordingStatusIndicator(style="notification")
        indicator._proxy = proxy

        self.assertTrue(indicator.show("正在录音", "Alt+3 再按停止"))
        self.assertEqual(indicator._notification_id, 41)
        self.assertTrue(indicator.show("正在识别", "即将自动发送"))
        indicator.close()

        self.assertEqual([call[0] for call in proxy.calls], [
            "Notify",
            "Notify",
            "CloseNotification",
        ])
        self.assertEqual(proxy.calls[0][1][1], 0)
        self.assertEqual(proxy.calls[1][1][1], 41)
        self.assertEqual(proxy.calls[2][1], (41,))

    def test_overlay_show_does_not_wait_for_slow_gtk_startup(self):
        slow_overlay = [
            sys.executable,
            "-u",
            "-c",
            (
                "import sys,time; "
                "time.sleep(0.30); "
                "print('READY', flush=True); "
                "list(sys.stdin)"
            ),
        ]
        indicator = RecordingStatusIndicator(
            style="overlay",
            overlay_command=slow_overlay,
        )
        started = time.perf_counter()
        self.assertTrue(indicator.show("正在录音", "Alt+1 再按停止"))
        caller_ms = (time.perf_counter() - started) * 1000.0

        # The old synchronous implementation took at least the artificial
        # 300 ms startup delay here. The IBus caller must now return at once.
        self.assertLess(caller_ms, 50.0)
        indicator.close()
        indicator.shutdown()
        self.assertIsNone(indicator._overlay_worker)

    def test_overlay_v2_datagram_is_nonblocking(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            socket_path = Path(temp_dir) / "overlay.sock"
            receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            receiver.bind(str(socket_path))
            receiver.settimeout(1.0)
            indicator = RecordingStatusIndicator(
                style="overlay",
                overlay_socket=str(socket_path),
            )
            try:
                timings_ms = []
                for index in range(50):
                    started = time.perf_counter()
                    self.assertTrue(
                        indicator.show(
                            "正在录音",
                            json.dumps({"index": index}),
                        )
                    )
                    timings_ms.append((time.perf_counter() - started) * 1000.0)

                packets = []
                while len(packets) < 50:
                    packets.append(json.loads(receiver.recv(4096).decode("utf-8")))

                self.assertLess(max(timings_ms), 10.0)
                self.assertEqual(packets[-1]["body"], json.dumps({"index": 49}))
            finally:
                indicator.shutdown()
                receiver.close()

    def test_overlay_v2_service_applies_only_latest_ready_batch(self):
        class FakeOverlay:
            def __init__(self):
                self.payloads = []

            def handle(self, payload):
                self.payloads.append(payload)
                return False

        with tempfile.TemporaryDirectory() as temp_dir:
            socket_path = Path(temp_dir) / "overlay.sock"
            receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            receiver.bind(str(socket_path))
            receiver.setblocking(False)
            sender = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            service = OverlayService(socket_path)
            service.socket = receiver
            service.overlay = FakeOverlay()
            try:
                for index in range(50):
                    sender.sendto(
                        json.dumps(
                            {"command": "show", "body": str(index)}
                        ).encode("utf-8"),
                        str(socket_path),
                    )
                self.assertTrue(
                    service._on_socket_ready(None, GLib.IOCondition.IN)
                )
                service._paint_pending()
                self.assertEqual(len(service.overlay.payloads), 1)
                self.assertEqual(service.overlay.payloads[0]["body"], "49")
            finally:
                sender.close()
                service.close()

    def test_overlay_v2_service_rejects_old_session_and_sequence(self):
        service = OverlayService(Path("/tmp/vocotype-overlay-test.sock"))
        self.assertTrue(service._accept_payload({"session_id": 4, "sequence": 1}))
        self.assertFalse(service._accept_payload({"session_id": 4, "sequence": 1}))
        self.assertFalse(service._accept_payload({"session_id": 3, "sequence": 99}))
        self.assertTrue(service._accept_payload({"session_id": 5, "sequence": 1}))

    def test_overlay_v2_missing_service_falls_back_to_notification(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            proxy = _FakeNotificationProxy()
            socket_path = Path(temp_dir) / "missing.sock"
            indicator = RecordingStatusIndicator(
                style="overlay",
                overlay_socket=str(socket_path),
            )
            indicator._proxy = proxy
            try:
                self.assertTrue(indicator.show("正在录音", "服务不可用"))
                self.assertTrue(indicator._overlay_unavailable)
                self.assertEqual([call[0] for call in proxy.calls], ["Notify"])

                receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                receiver.bind(str(socket_path))
                try:
                    # Recovery is cooldown based, but remains non-blocking;
                    # move the test clock past the cooldown explicitly.
                    indicator._overlay_retry_at = time.monotonic() - 1.0
                    self.assertTrue(indicator.show("服务已恢复", ""))
                    self.assertEqual(
                        json.loads(receiver.recv(4096).decode("utf-8"))["summary"],
                        "服务已恢复",
                    )
                finally:
                    receiver.close()
            finally:
                indicator.shutdown()

    @unittest.skipUnless(
        os.environ.get("DISPLAY")
        or os.environ.get("WAYLAND_DISPLAY")
        or os.environ.get("BROADWAY_DISPLAY"),
        "Overlay focus isolation needs a graphical session",
    )
    def test_overlay_is_non_focusable(self):
        from gi.repository import Gtk

        ok, _ = Gtk.init_check()
        if not ok:
            self.skipTest("GTK is unavailable")
        overlay = StatusOverlay()
        try:
            self.assertFalse(overlay.window.get_accept_focus())
            self.assertFalse(overlay.window.get_focus_on_map())
            if hasattr(overlay.window, "get_can_focus"):
                self.assertFalse(overlay.window.get_can_focus())
        finally:
            overlay.window.destroy()

    @unittest.skipUnless(
        os.environ.get("DISPLAY")
        or os.environ.get("WAYLAND_DISPLAY")
        or os.environ.get("BROADWAY_DISPLAY"),
        "Overlay service integration needs a graphical session",
    )
    def test_overlay_v2_service_coalesces_and_exits(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp_dir:
            socket_path = Path(temp_dir) / "overlay.sock"
            environment = os.environ.copy()
            environment["PYTHONPATH"] = os.pathsep.join(
                [str(root), environment.get("PYTHONPATH", "")]
            )
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(root / "ibus" / "status_overlay_service.py"),
                    "--socket",
                    str(socket_path),
                ],
                cwd=str(root),
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                ready = ""
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and process.poll() is None:
                    readable, _, _ = select.select([process.stdout], [], [], 0.05)
                    if readable:
                        ready = process.stdout.readline().strip()
                        break
                if ready != "READY":
                    stderr = process.stderr.read() if process.stderr else ""
                    self.fail(f"Overlay v2 service did not become ready: {stderr}")

                sender = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                try:
                    for index in range(20):
                        sender.sendto(
                            json.dumps(
                                {
                                    "command": "show",
                                    "summary": "正在录音",
                                    "body": str(index),
                                    "phase": "recording",
                                    "mode": "normal",
                                },
                                ensure_ascii=False,
                            ).encode("utf-8"),
                            str(socket_path),
                        )
                    sender.sendto(b'{"command":"exit"}', str(socket_path))
                finally:
                    sender.close()

                process.wait(timeout=3.0)
                self.assertEqual(process.returncode, 0)
                self.assertFalse(socket_path.exists())
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=2.0)

    def test_status_overlay_maps_all_five_modes(self):
        self.assertEqual(
            RecordingStatusIndicator._mode_for_summary("正在录音", "Alt+1"),
            "normal",
        )
        self.assertEqual(
            RecordingStatusIndicator._mode_for_summary("正在录音 · 长句润色"),
            "long",
        )
        self.assertEqual(
            RecordingStatusIndicator._mode_for_summary("正在录音 · 自动发送"),
            "submit",
        )
        self.assertEqual(
            RecordingStatusIndicator._mode_for_summary("正在录音 · Ask AI"),
            "ask",
        )
        self.assertEqual(
            RecordingStatusIndicator._mode_for_summary("正在录音 · 语音翻译"),
            "translate",
        )

    def test_status_error_has_error_phase(self):
        self.assertEqual(
            RecordingStatusIndicator._phase_for_summary("操作未完成"),
            "error",
        )

    def test_repeat_last_dictation_direct_edit_command(self):
        engine = _FakeHistoryEditEngine()
        engine._dictation_history.remember("上一条语音")
        snapshot = SurroundingSnapshot(
            text="开头结尾",
            cursor_pos=2,
            anchor_pos=2,
            selected_text="",
        )
        result = engine._apply_direct_edit_command(snapshot, "重复上一条语音")
        self.assertTrue(result.handled)
        self.assertEqual(result.new_text, "开头上一条语音结尾")
        self.assertTrue(result.record_history)

    def test_committed_dictation_records_mode_but_diagnostic_probe_does_not(self):
        engine = _FakeCommitEngine()

        engine._commit_text("长句结果", history_mode="long")
        engine._commit_text("内部探针", mutation_source="diagnostic")

        self.assertEqual(engine._dictation_history.snapshot(), ("长句结果",))
        self.assertEqual(engine._dictation_history.entries_snapshot()[0].mode, "long")

    def test_ask_ai_replaces_only_captured_selection(self):
        engine = _FakeAssistantEngine(active=True, generation=4)
        snapshot = SurroundingSnapshot(
            text="前缀旧文字后缀",
            cursor_pos=5,
            anchor_pos=2,
            selected_text="旧文字",
        )
        result = engine._replace_assistant_result("新内容", snapshot, 4)

        self.assertFalse(result)
        self.assertEqual(len(engine.replacements), 1)
        replacement = engine.replacements[0]
        self.assertEqual(replacement[0], "前缀新内容后缀")
        self.assertEqual(replacement[1], snapshot.text)

    def test_translation_selection_replacement_uses_distinct_hint(self):
        engine = _FakeAssistantEngine(active=True, generation=4)
        snapshot = SurroundingSnapshot(
            text="前缀旧文字后缀",
            cursor_pos=5,
            anchor_pos=2,
            selected_text="旧文字",
        )
        engine._replace_assistant_result("new text", snapshot, 4, "翻译选区完成")
        self.assertEqual(engine.replacements[0][4], "翻译选区完成")

    def test_ask_ai_focus_change_preserves_result_in_clipboard(self):
        engine = _FakeAssistantEngine(active=False, generation=5)
        snapshot = SurroundingSnapshot(
            text="旧文字",
            cursor_pos=3,
            anchor_pos=0,
            selected_text="旧文字",
        )
        result = engine._replace_assistant_result("AI 结果", snapshot, 4)

        self.assertFalse(result)
        self.assertEqual(engine.replacements, [])
        self.assertEqual(engine.copied, ["AI 结果"])
        self.assertIn("焦点已变化", engine.errors[0][0])

    def test_lifecycle_diagnostics_contain_lengths_not_user_text(self):
        context = _FakeLifecycleEngine()._build_lifecycle_context(
            include_surrounding=True
        )
        self.assertNotIn("当前秘密", context)
        self.assertNotIn("前文秘密", context)
        self.assertNotIn("window=", context)
        self.assertIn("prev_len=4", context)
        self.assertIn("cur_len=4", context)


if __name__ == "__main__":
    unittest.main()
