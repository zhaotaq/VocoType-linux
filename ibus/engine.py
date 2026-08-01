#!/usr/bin/env python3
"""VoCoType IBus Engine - PTT语音输入法引擎

按住F9说话，松开后识别并输入到光标处（极速模式）。
按住Shift+F9可启用长句模式，支持可选 SLM 润色。
其他按键转发给 Rime 处理。
"""

from __future__ import annotations

import logging
import re
import threading
import queue
import tempfile
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, TYPE_CHECKING

import numpy as np

import gi
gi.require_version('IBus', '1.0')
from gi.repository import IBus, GLib

from app.audio_utils import (
    InputDeviceDecision,
    SAMPLE_RATE,
    DEFAULT_NATIVE_SAMPLE_RATE,
    load_audio_config,
    resolve_input_device,
    resolve_system_input_device,
    resample_audio,
)
from app.config import DEFAULT_CONFIG, load_config
from app.dictation_history import DictationHistory
from app.endpoint_detection import EndpointSettings, VoiceEndpointDetector
from app.latency_metrics import LatencyMetrics
from app.rime_context import contextual_candidate_order, normalize_rime_preedit
from app.rime_profile import resolve_rime_profile
from app.slm_polisher import SLMPolisher
from app.text_corrections import TextCorrectionManager
from app.typing_assistant import (
    PendingTypingSuggestion,
    TypingAssistantSettings,
    is_sentence_closing_commit,
    sentence_window_before_cursor,
)
from app.voice_commands import VoiceCommandProcessor
from app.voice_session import VoiceSessionController
from app.workflows import WorkflowDecision, WorkflowManager
from ibus.status_indicator import RecordingStatusIndicator

if TYPE_CHECKING:
    from pyrime.session import Session as RimeSession

logger = logging.getLogger(__name__)

# 音频参数
BLOCK_MS = 20
# Avoid feeding complete silence/near-silence to an ASR model, which can
# otherwise hallucinate a short, unrelated phrase.
MIN_AUDIO_RMS = 8.0
MIN_AUDIO_PEAK = 32
DEFAULT_IBUS_CONFIG_PATH = "~/.config/vocotype/ibus.json"
_CAPTURE_WAKEUP = object()

AUDIO_DEVICE, CONFIGURED_SAMPLE_RATE = load_audio_config()


def load_ibus_config() -> dict:
    """Load IBus runtime config with safe fallback."""
    config_path = os.environ.get("VOCOTYPE_IBUS_CONFIG", DEFAULT_IBUS_CONFIG_PATH)
    expanded_path = os.path.expanduser(config_path)
    if not os.path.exists(expanded_path):
        return dict(DEFAULT_CONFIG)

    try:
        return load_config(expanded_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("加载 IBus 配置失败(%s): %s，回退默认配置", expanded_path, exc)
        return dict(DEFAULT_CONFIG)


@dataclass
class SurroundingSnapshot:
    """周边文本快照（用于语音编辑）"""

    text: str
    cursor_pos: int
    anchor_pos: int
    selected_text: str


@dataclass
class DirectEditResult:
    """结构化语音编辑命令执行结果"""

    handled: bool
    new_text: Optional[str] = None
    record_history: bool = True
    hint: str = ""
    mode: str = "replace"  # replace / key_events / no_replace / commit_only
    key_events: tuple[tuple[int, int, int], ...] = ()


@dataclass
class VoiceToggleHotkey:
    keyvals: tuple[int, ...]
    modifiers: tuple[str, ...]
    modifier_keyvals: tuple[int, ...]


class VoCoTypeEngine(IBus.Engine):
    """VoCoType IBus语音输入引擎"""

    __gtype_name__ = 'VoCoTypeEngine'

    VOICE_HOTKEY_MODIFIERS = ("ctrl", "shift", "alt", "super")
    VOICE_TOGGLE_RELEASE_SUPPRESS_SEC = 0.45

    @staticmethod
    def _canonical_modifier(token: str) -> Optional[str]:
        lowered = token.lower().strip()
        if lowered in ("ctrl", "control", "ctl"):
            return "ctrl"
        if lowered == "shift":
            return "shift"
        if lowered in ("alt", "mod1"):
            return "alt"
        if lowered in ("super", "win", "meta", "cmd", "mod4"):
            return "super"
        return None

    @classmethod
    def _modifier_keyvals_for_name(cls, modifier: str) -> tuple[int, ...]:
        if modifier == "ctrl":
            return (int(IBus.KEY_Control_L), int(IBus.KEY_Control_R))
        if modifier == "shift":
            return (int(IBus.KEY_Shift_L), int(IBus.KEY_Shift_R))
        if modifier == "alt":
            return (int(IBus.KEY_Alt_L), int(IBus.KEY_Alt_R), int(IBus.KEY_Meta_L), int(IBus.KEY_Meta_R))
        if modifier == "super":
            return (int(IBus.KEY_Super_L), int(IBus.KEY_Super_R))
        return ()

    @classmethod
    def _keyvals_for_hotkey_token(cls, token: str) -> tuple[int, ...]:
        normalized = token.lower().strip()
        if not normalized:
            return ()

        if len(normalized) == 1 and normalized.isdigit():
            digit = int(normalized)
            return (int(getattr(IBus, f"KEY_{digit}")),)

        if len(normalized) == 1 and normalized.isalpha():
            value = getattr(IBus, f"KEY_{normalized}", None)
            return (int(value),) if value is not None else ()

        function_match = re.fullmatch(r"f([1-9]|1[0-2])", normalized)
        if function_match:
            value = getattr(IBus, f"KEY_F{function_match.group(1)}", None)
            return (int(value),) if value is not None else ()

        return ()

    def _parse_voice_hotkey(self, spec: str) -> Optional[VoiceToggleHotkey]:
        tokens = [token for token in re.split(r"\s*\+\s*", spec.strip()) if token]
        if not tokens:
            return None

        modifiers: list[str] = []
        keyvals: tuple[int, ...] = ()
        for token in tokens:
            modifier = self._canonical_modifier(token)
            if modifier:
                if modifier not in modifiers:
                    modifiers.append(modifier)
                continue

            if keyvals:
                return None
            keyvals = self._keyvals_for_hotkey_token(token)
            if not keyvals:
                return None

        if not keyvals or not modifiers:
            return None

        modifier_keyvals: list[int] = []
        for modifier in modifiers:
            modifier_keyvals.extend(self._modifier_keyvals_for_name(modifier))

        return VoiceToggleHotkey(
            keyvals=keyvals,
            modifiers=tuple(modifiers),
            modifier_keyvals=tuple(dict.fromkeys(modifier_keyvals)),
        )

    def _load_voice_hotkey(self, config_key: str, default_spec: str) -> VoiceToggleHotkey:
        hotkeys_config = self._runtime_config.get("hotkeys", {})
        spec = default_spec
        if isinstance(hotkeys_config, dict):
            configured = hotkeys_config.get(config_key)
            if isinstance(configured, str) and configured.strip():
                spec = configured.strip()

        hotkey = self._parse_voice_hotkey(spec)
        if hotkey is not None:
            return hotkey

        logger.warning("语音快捷键配置无效(%s=%r)，回退到 %s", config_key, spec, default_spec)
        fallback = self._parse_voice_hotkey(default_spec)
        if fallback is None:
            raise RuntimeError(f"默认语音快捷键不可用: {default_spec}")
        return fallback

    @staticmethod
    def _describe_voice_hotkey(hotkey: VoiceToggleHotkey) -> str:
        modifier_names = {
            "ctrl": "Ctrl",
            "shift": "Shift",
            "alt": "Alt",
            "super": "Super",
        }
        key_name = "?"
        first_keyval = hotkey.keyvals[0] if hotkey.keyvals else 0
        if IBus.KEY_0 <= first_keyval <= IBus.KEY_9:
            key_name = chr(ord("0") + int(first_keyval - IBus.KEY_0))
        elif IBus.KEY_a <= first_keyval <= IBus.KEY_z:
            key_name = chr(ord("a") + int(first_keyval - IBus.KEY_a))
        else:
            for index in range(1, 13):
                if first_keyval == getattr(IBus, f"KEY_F{index}", None):
                    key_name = f"F{index}"
                    break
        return "+".join([*(modifier_names.get(m, m) for m in hotkey.modifiers), key_name])

    @staticmethod
    def _modifier_held(name: str, state: int) -> bool:
        if name == "ctrl":
            return bool(state & IBus.ModifierType.CONTROL_MASK)
        if name == "shift":
            return bool(state & IBus.ModifierType.SHIFT_MASK)
        if name == "alt":
            return bool(state & IBus.ModifierType.MOD1_MASK)
        if name == "super":
            return bool(
                state
                & (IBus.ModifierType.SUPER_MASK | IBus.ModifierType.MOD4_MASK)
            )
        return False

    def _voice_hotkey_matches(
        self,
        hotkey: VoiceToggleHotkey,
        keyval: int,
        state: int,
    ) -> bool:
        if keyval not in hotkey.keyvals:
            return False

        required = set(hotkey.modifiers)
        for modifier in self.VOICE_HOTKEY_MODIFIERS:
            held = self._modifier_held(modifier, state)
            if modifier in required:
                if not held:
                    return False
            elif held:
                return False
        return True

    # PTT触发键
    PTT_KEYVAL = IBus.KEY_F9
    # Linux evdev keycode for physical F9. This keeps PTT working even when
    # desktop firmware maps top-row F keys to media keyvals under Fn-lock.
    PTT_FALLBACK_KEYCODE = 67
    # 调试探针：Ctrl+F9 读取 surrounding text 并回填
    SURROUNDING_PROBE_CTRL_MASK = IBus.ModifierType.CONTROL_MASK
    EDIT_HISTORY_LIMIT = 20
    _PUNCTUATION_MAP = {
        "句号": "。",
        "逗号": "，",
        "问号": "？",
        "感叹号": "！",
        "冒号": "：",
        "分号": "；",
        "引号": "“”",
    }
    _KEYCODE_HINTS = {
        IBus.KEY_Left: 105,
        IBus.KEY_Right: 106,
        IBus.KEY_Up: 103,
        IBus.KEY_Down: 108,
        IBus.KEY_Home: 102,
        IBus.KEY_End: 107,
        IBus.KEY_Return: 28,
        IBus.KEY_a: 30,
        IBus.KEY_z: 44,
    }
    _CAPABILITY_FLAGS = (
        (int(IBus.Capabilite.PREEDIT_TEXT), "preedit"),
        (int(IBus.Capabilite.AUXILIARY_TEXT), "aux"),
        (int(IBus.Capabilite.LOOKUP_TABLE), "lookup"),
        (int(IBus.Capabilite.FOCUS), "focus"),
        (int(IBus.Capabilite.PROPERTY), "property"),
        (int(IBus.Capabilite.SURROUNDING_TEXT), "surrounding"),
        (int(IBus.Capabilite.OSK), "osk"),
        (int(IBus.Capabilite.SYNC_PROCESS_KEY), "sync_key"),
    )

    # 全局session跟踪（用于调试）
    _active_sessions = set()
    _session_lock = threading.Lock()

    # 共享ASR服务（跨engine实例复用，避免重复加载模型）
    _shared_asr_server = None
    _shared_asr_lock = threading.Lock()
    _shared_asr_initializing = False
    _shared_asr_ready = threading.Event()
    _shared_asr_init_error: Optional[str] = None
    _shared_asr_generation = 0

    def __init__(self, bus: IBus.Bus, object_path: str):
        # 需要显式传入 DBus 连接与 object_path，避免 GLib g_variant object_path 断言失败。
        super().__init__(connection=bus.get_connection(), object_path=object_path)
        self._bus = bus
        self._object_path = object_path

        # 状态
        self._is_recording = False
        self._recording_long_mode = False
        self._recording_edit_mode = False
        self._recording_auto_submit = False
        self._recording_assistant_mode = ""
        self._recording_by_toggle = False
        self._recording_workflow = WorkflowDecision()
        self._suppress_voice_toggle_release_until = 0.0
        # Ignore auto-repeat while one Alt+number key is physically held.
        # Without this latch a slightly long press can start and immediately
        # stop a recording, which looks like the shortcut did nothing.
        self._pressed_voice_toggle_keyvals: set[int] = set()
        self._audio_frames: list[np.ndarray] = []
        self._audio_queue: queue.Queue = queue.Queue(maxsize=500)
        self._audio_callback_status_count = 0
        self._audio_input_overflow_count = 0
        self._audio_queue_dropped_blocks = 0
        self._stop_event = threading.Event()
        self._capture_thread: Optional[threading.Thread] = None
        self._capture_stop_event: Optional[threading.Event] = None
        self._endpoint_detector: Optional[VoiceEndpointDetector] = None
        self._stream = None
        self._edit_snapshot: Optional[SurroundingSnapshot] = None
        self._assistant_snapshot: Optional[SurroundingSnapshot] = None
        self._edit_undo_stack: list[str] = []
        self._edit_redo_stack: list[str] = []
        self._voice_clipboard = ""
        self._engine_enabled = False
        self._has_focus = False
        self._focus_generation = 0
        self._recording_focus_generation = 0
        # Monotonic recording session token.  Background ASR/SLM callbacks
        # carry this token so a late result from an older recording cannot
        # repaint the current status or commit into a newer session.
        self._voice_session_id = 0
        self._voice_session_controller = VoiceSessionController()
        self._latency_metrics = LatencyMetrics()
        self._replace_capability_state = "unknown"  # unknown/supported/unsupported
        self._last_text_change_source = "none"  # none / voice_edit / app_commit
        self._last_internal_edit_text: Optional[str] = None
        self._client_capabilities = 0
        self._window_context_cache = "window=unavailable(reason=not-collected)"
        self._window_context_cache_ts = 0.0

        # 运行配置（用于长句模式）
        self._runtime_config = load_ibus_config()
        self._rime_profile = resolve_rime_profile(self._runtime_config)
        self._slm_polisher = SLMPolisher(self._runtime_config.get("slm", {}))
        self._typing_assistant_settings = TypingAssistantSettings.from_mapping(
            self._runtime_config.get("typing_assistant", {})
        )
        self._typing_generation = 0
        self._typing_timer_id = 0
        self._typing_request_active = False
        self._typing_pending: Optional[PendingTypingSuggestion] = None
        self._typing_suppressed_release_keyvals: set[int] = set()
        self._input_purpose = None
        self._input_hints = None
        slm_config = self._runtime_config.get("slm", {})
        self._slm_fallback_to_original = (
            bool(slm_config.get("fallback_to_original", True))
            if isinstance(slm_config, dict)
            else True
        )
        self._workflow_manager = WorkflowManager(
            self._runtime_config.get("workflows", {})
        )
        self._voice_command_processor = VoiceCommandProcessor(
            self._runtime_config.get("voice_commands", {})
        )
        self._correction_manager = TextCorrectionManager(
            self._runtime_config.get("corrections", {})
        )
        assistant_config = self._runtime_config.get("assistant", {})
        if not isinstance(assistant_config, dict):
            assistant_config = {}
        self._assistant_enabled = bool(assistant_config.get("enabled", False))
        self._assistant_ask_requires_selection = bool(
            assistant_config.get("ask_requires_selection", True)
        )
        self._assistant_translation_target = str(
            assistant_config.get("translation_target", "English") or "English"
        ).strip()[:80]
        try:
            assistant_max_source = int(assistant_config.get("max_source_chars", 12000))
        except (TypeError, ValueError):
            assistant_max_source = 12000
        self._assistant_max_source_chars = max(256, min(100000, assistant_max_source))
        try:
            assistant_max_output = int(assistant_config.get("max_output_chars", 8000))
        except (TypeError, ValueError):
            assistant_max_output = 8000
        self._assistant_max_output_chars = max(256, min(50000, assistant_max_output))
        logger.info("IBus SLM 长句润色: enabled=%s", self._slm_polisher.enabled)
        logger.info(
            "IBus SLM 密钥来源: source=%s configured=%s",
            self._slm_polisher.api_key_source,
            bool(self._slm_polisher.api_key),
        )
        logger.info("IBus 工作流: enabled=%s", self._workflow_manager.enabled)
        logger.info("IBus 确定性语音格式命令: enabled=%s", self._voice_command_processor.enabled)
        logger.info("IBus 个人纠错表: enabled=%s", self._correction_manager.enabled)
        logger.info(
            "IBus Rime 配置: source=%s user=%s schema=%s learning=%s grammar=%s model=%s",
            self._rime_profile.source,
            self._rime_profile.user_data_dir,
            self._rime_profile.schema,
            self._rime_profile.learning_enabled,
            self._rime_profile.grammar_enabled,
            self._rime_profile.grammar_available,
        )
        logger.info(
            "IBus 实体键盘 AI 纠错: enabled=%s mode=%s idle_ms=%s",
            self._typing_assistant_settings.enabled,
            self._typing_assistant_settings.mode,
            self._typing_assistant_settings.idle_ms,
        )
        logger.info(
            "IBus AI 助手模式: enabled=%s target=%s",
            self._assistant_enabled,
            self._assistant_translation_target,
        )
        ui_config = self._runtime_config.get("ui", {})
        external_status_enabled = (
            bool(ui_config.get("external_status", True))
            if isinstance(ui_config, dict)
            else True
        )
        self._status_indicator = RecordingStatusIndicator(
            enabled=external_status_enabled,
            style=str(ui_config.get("status_style", "auto")),
        )
        self._voice_status_generation = 0
        output_config = self._runtime_config.get("output", {})
        try:
            configured_submit_delay = int(output_config.get("auto_submit_delay_ms", 120))
        except (AttributeError, TypeError, ValueError):
            configured_submit_delay = 120
        self._auto_submit_delay_ms = max(0, min(2000, configured_submit_delay))
        try:
            configured_history_size = int(output_config.get("max_history", 5))
        except (AttributeError, TypeError, ValueError):
            configured_history_size = 5
        persist_history = bool(output_config.get("persist_history", False))
        try:
            persistent_history_limit = int(
                output_config.get("persistent_history_limit", 50)
            )
        except (AttributeError, TypeError, ValueError):
            persistent_history_limit = 50
        history_path = str(
            output_config.get(
                "history_file",
                "~/.local/state/vocotype/dictation-history.json",
            )
            or ""
        ).strip()
        self._dictation_history = DictationHistory(
            persistent_history_limit if persist_history else configured_history_size,
            persist_path=history_path if persist_history and history_path else None,
        )

        # ASR服务使用类级共享实例
        self._native_sample_rate = CONFIGURED_SAMPLE_RATE
        audio_config = self._runtime_config.get("audio", {})
        try:
            configured_preflight_ms = int(
                audio_config.get("preflight_timeout_ms", 250)
            )
        except (AttributeError, TypeError, ValueError):
            configured_preflight_ms = 250
        self._audio_preflight_timeout_ms = max(50, min(1000, configured_preflight_ms))
        self._endpoint_settings = EndpointSettings.from_mapping(
            self._runtime_config.get("vad", {})
        )
        logger.info(
            "IBus 说完自动停止: enabled=%s silence_ms=%d max_recording_ms=%d",
            self._endpoint_settings.enabled,
            self._endpoint_settings.silence_ms,
            self._endpoint_settings.max_recording_ms,
        )

        # Rime 集成（使用 pyrime 直接调用 librime）
        # 如果未安装 pyrime，则禁用 Rime 集成
        self._rime_session: Optional[RimeSession] = None
        self._rime_context_session: Optional[RimeSession] = None
        self._rime_available = self._check_rime_available()
        self._rime_enabled = self._rime_available  # 只有 pyrime 可用时才启用
        self._rime_init_lock = threading.Lock()
        runtime_rime_config = self._runtime_config.get("rime", {})
        if not isinstance(runtime_rime_config, dict):
            runtime_rime_config = {}
        contextual_config = runtime_rime_config.get("contextual_ranking", {})
        if not isinstance(contextual_config, dict):
            contextual_config = {}
        self._rime_contextual_enabled = bool(
            contextual_config.get("enabled", True)
        )
        try:
            self._rime_context_max_previous_chars = max(
                1,
                min(32, int(contextual_config.get("max_previous_chars", 12))),
            )
        except (TypeError, ValueError):
            self._rime_context_max_previous_chars = 12
        try:
            self._rime_context_max_code_chars = max(
                4,
                min(128, int(contextual_config.get("max_code_chars", 48))),
            )
        except (TypeError, ValueError):
            self._rime_context_max_code_chars = 48
        try:
            self._rime_context_ttl_seconds = max(
                0.5,
                min(30.0, int(contextual_config.get("ttl_ms", 5000)) / 1000.0),
            )
        except (TypeError, ValueError):
            self._rime_context_ttl_seconds = 5.0
        self._rime_previous_code = ""
        self._rime_previous_commit = ""
        self._rime_previous_commit_at = 0.0
        self._rime_shadow_code = ""
        self._rime_display_order: tuple[int, ...] = ()
        self._rime_display_cursor = 0
        self._rime_select_keys = "1234567890"
        self._normal_record_hotkey = self._load_voice_hotkey(
            "ibus_normal_toggle",
            "Alt+1",
        )
        self._long_record_hotkey = self._load_voice_hotkey(
            "ibus_long_toggle",
            "Alt+2",
        )
        self._submit_record_hotkey = self._load_voice_hotkey(
            "ibus_submit_toggle",
            "Alt+3",
        )
        self._ask_record_hotkey = self._load_voice_hotkey(
            "ibus_ask_toggle",
            "Alt+4",
        )
        self._translate_record_hotkey = self._load_voice_hotkey(
            "ibus_translate_toggle",
            "Alt+5",
        )
        assistant_hotkeys = (self._ask_record_hotkey, self._translate_record_hotkey)
        self._voice_toggle_keyvals = tuple(
            sorted(
                set(self._normal_record_hotkey.keyvals)
                | set(self._long_record_hotkey.keyvals)
                | set(self._submit_record_hotkey.keyvals)
                | {
                    keyval
                    for hotkey in assistant_hotkeys
                    for keyval in hotkey.keyvals
                }
            )
        )
        self._voice_toggle_modifier_keyvals = tuple(
            sorted(
                set(self._normal_record_hotkey.modifier_keyvals)
                | set(self._long_record_hotkey.modifier_keyvals)
                | set(self._submit_record_hotkey.modifier_keyvals)
                | {
                    keyval
                    for hotkey in assistant_hotkeys
                    for keyval in hotkey.modifier_keyvals
                }
            )
        )
        self._pyatspi_module = None
        self._pyatspi_available: Optional[bool] = None
        self._pyatspi_error_logged = False
        self._last_lifecycle_log: dict[str, tuple[float, str]] = {}
        logger.info(
            "IBus 语音快捷键: normal=%s long=%s submit=%s ask=%s translate=%s assistant_enabled=%s",
            self._describe_voice_hotkey(self._normal_record_hotkey),
            self._describe_voice_hotkey(self._long_record_hotkey),
            self._describe_voice_hotkey(self._submit_record_hotkey),
            self._describe_voice_hotkey(self._ask_record_hotkey),
            self._describe_voice_hotkey(self._translate_record_hotkey),
            self._assistant_enabled,
        )

        if self._rime_available:
            logger.info(
                "VoCoTypeEngine 实例已创建（Rime 集成已启用, path=%s）",
                self._object_path,
            )
        else:
            logger.info(
                "VoCoTypeEngine 实例已创建（纯语音模式，Rime 集成未启用, path=%s）",
                self._object_path,
            )

    def _check_rime_available(self) -> bool:
        """检查 pyrime 是否可用"""
        try:
            import pyrime
            return True
        except ImportError:
            logger.info("pyrime 未安装，Rime 集成功能将被禁用")
            return False

    @staticmethod
    def _audio_has_signal(audio_data: np.ndarray) -> tuple[bool, float, int]:
        """Return whether a captured int16 buffer contains usable signal."""

        if audio_data.size == 0:
            return False, 0.0, 0
        values = np.asarray(audio_data, dtype=np.int32).reshape(-1)
        rms = float(np.sqrt(np.mean(values.astype(np.float64) ** 2)))
        peak = int(np.max(np.abs(values)))
        return bool(rms >= MIN_AUDIO_RMS or peak >= MIN_AUDIO_PEAK), rms, peak

    def _format_capabilities(self, caps: Optional[int] = None) -> str:
        value = int(self._client_capabilities if caps is None else caps)
        names = [
            name for flag, name in self._CAPABILITY_FLAGS
            if value & flag
        ]
        return "|".join(names) if names else "-"

    @staticmethod
    def _run_debug_command(argv: list[str], timeout: float = 0.2) -> str:
        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except Exception:
            return ""
        if result.returncode != 0:
            return ""
        return result.stdout.strip()

    def _get_active_window_context(self) -> str:
        now = time.monotonic()
        if (
            self._window_context_cache
            and (now - self._window_context_cache_ts) < 0.5
        ):
            return self._window_context_cache

        session_type = os.environ.get("XDG_SESSION_TYPE", "") or "unknown"
        xprop = shutil.which("xprop")
        if not xprop:
            summary = f"window=unavailable(session={session_type}, reason=xprop-missing)"
            self._window_context_cache = summary
            self._window_context_cache_ts = now
            return summary

        active_window = self._run_debug_command([xprop, "-root", "_NET_ACTIVE_WINDOW"])
        match = re.search(r"window id # (0x[0-9a-fA-F]+)", active_window)
        if not match:
            summary = f"window=unavailable(session={session_type}, reason=no-active-window)"
            self._window_context_cache = summary
            self._window_context_cache_ts = now
            return summary

        window_id = match.group(1)
        if window_id == "0x0":
            summary = f"window=unavailable(session={session_type}, reason=window-id-0)"
            self._window_context_cache = summary
            self._window_context_cache_ts = now
            return summary

        details = self._run_debug_command(
            [xprop, "-id", window_id, "WM_CLASS", "_NET_WM_NAME", "WM_NAME", "_NET_WM_PID"]
        )

        wm_class = ""
        title = ""
        pid = ""
        for line in details.splitlines():
            if line.startswith("WM_CLASS"):
                quoted = re.findall(r'"([^"]*)"', line)
                wm_class = "/".join(filter(None, quoted))
            elif line.startswith("_NET_WM_NAME") or line.startswith("WM_NAME"):
                quoted = re.findall(r'"([^"]*)"', line)
                if quoted:
                    title = quoted[0]
                elif "=" in line:
                    title = line.split("=", 1)[1].strip()
            elif line.startswith("_NET_WM_PID") and "=" in line:
                pid = line.split("=", 1)[1].strip()

        cmd = ""
        ps_cmd = shutil.which("ps")
        if pid and ps_cmd:
            cmd_output = self._run_debug_command(
                [ps_cmd, "-p", pid, "-o", "comm=", "-o", "args="],
                timeout=0.2,
            )
            if cmd_output:
                cmd = self._clip_probe_text(cmd_output, 96)

        summary_parts = [f"id={window_id}"]
        if wm_class:
            summary_parts.append(f"class='{self._clip_probe_text(wm_class, 48)}'")
        if title:
            summary_parts.append(f"title='{self._clip_probe_text(title, 64)}'")
        if pid:
            summary_parts.append(f"pid={pid}")
        if cmd:
            summary_parts.append(f"cmd='{cmd}'")

        summary = "window=" + " ".join(summary_parts)
        self._window_context_cache = summary
        self._window_context_cache_ts = now
        return summary

    def _get_surrounding_debug_context(self) -> str:
        if not self._supports_surrounding_text():
            return "sur=unsupported"

        snapshot, error = self._capture_surrounding_snapshot()
        if snapshot is None:
            reason = self._clip_probe_text(error, 64) or "unknown"
            return f"sur=unavailable reason='{reason}'"

        current_sentence, previous_sentence = self._extract_sentence_window(
            snapshot.text,
            snapshot.cursor_pos,
        )
        return (
            "sur="
            f"len={len(snapshot.text)} cursor={snapshot.cursor_pos} anchor={snapshot.anchor_pos} "
            f"sel={len(snapshot.selected_text)} "
            f"prev_len={len(previous_sentence)} cur_len={len(current_sentence)}"
        )

    def _build_lifecycle_context(self, include_surrounding: bool = False) -> str:
        parts = [
            f"path={self._object_path}",
            f"enabled={int(self._engine_enabled)}",
            f"focus={int(self._has_focus)}",
            f"active={int(self._is_engine_active())}",
            f"recording={int(self._is_recording)}",
            f"long={int(self._recording_long_mode)}",
            f"edit={int(self._recording_edit_mode)}",
            f"caps=0x{self._client_capabilities:x}[{self._format_capabilities()}]",
            (
                "rime="
                f"available:{int(self._rime_available)} "
                f"enabled:{int(self._rime_enabled)} "
                f"session:{int(self._rime_session is not None)}"
            ),
        ]
        if include_surrounding:
            parts.append(self._get_surrounding_debug_context())
        return "; ".join(parts)

    def _log_lifecycle(self, event: str, include_surrounding: bool = False) -> None:
        logger.debug(
            "Lifecycle[%s]: %s",
            event,
            self._build_lifecycle_context(include_surrounding=include_surrounding),
        )

    def _resolve_input_device(self, sd):
        """Select an input device and retain an explainable fallback state."""
        decision = resolve_input_device(sd, AUDIO_DEVICE)
        self._input_device_decision = decision
        if decision.available:
            if decision.fallback_used:
                logger.warning("%s", decision.message)
            else:
                logger.info("麦克风选择完成: status=%s", decision.status)
            return decision.device
        logger.warning("%s", decision.message)
        return None

    def _preflight_input_device(self, sd, device, sample_rate) -> str:
        """Validate the selected microphone before entering transcription."""
        try:
            info = sd.query_devices(device if device is not None else None, kind="input")
        except TypeError:
            info = sd.query_devices(device if device is not None else None)
        except Exception as exc:
            raise RuntimeError(f"无法查询麦克风设备: {exc}") from exc

        if not isinstance(info, dict) or info.get("max_input_channels", 0) <= 0:
            raise RuntimeError("当前输入设备没有可用的麦克风通道")

        try:
            sd.check_input_settings(
                device=device,
                samplerate=sample_rate,
                channels=1,
                dtype="int16",
            )
        except Exception as exc:
            name = str(info.get("name", "当前输入设备"))
            raise RuntimeError(f"麦克风“{name}”不支持当前采样设置") from exc

        return str(info.get("name", "unknown"))

    def _resolve_sample_rate(self, sd, device, preferred):
        """选择可用采样率，优先使用指定值。"""
        if preferred:
            try:
                sd.check_input_settings(
                    device=device,
                    samplerate=preferred,
                    channels=1,
                    dtype="int16",
                )
                return preferred
            except Exception:
                pass

        try:
            info = sd.query_devices(device if device is not None else None, kind="input")
            default_sr = int(info.get("default_samplerate", 0)) if info else 0
            if default_sr:
                sd.check_input_settings(
                    device=device,
                    samplerate=default_sr,
                    channels=1,
                    dtype="int16",
                )
                return default_sr
        except Exception:
            pass

        return preferred or SAMPLE_RATE

    def _input_stream_candidates(self, sd, primary) -> list[int | str | None]:
        """Return a small, ordered set of distinct input candidates."""
        candidates: list[int | str | None] = []
        seen_names: set[str] = set()
        seen_values: set[tuple[str, str]] = set()

        def add(candidate) -> None:
            value_key = (type(candidate).__name__, repr(candidate))
            if value_key in seen_values:
                return
            try:
                try:
                    info = sd.query_devices(candidate, kind="input")
                except TypeError:
                    info = sd.query_devices(candidate)
            except Exception:
                return
            if not isinstance(info, dict):
                return
            try:
                channels = int(info.get("max_input_channels", 0) or 0)
            except (TypeError, ValueError):
                return
            if channels <= 0:
                return
            normalized_name = " ".join(str(info.get("name", "")).split()).casefold()
            if normalized_name and normalized_name in seen_names:
                return
            seen_values.add(value_key)
            if normalized_name:
                seen_names.add(normalized_name)
            candidates.append(candidate)

        add(primary)
        add(resolve_system_input_device(sd))
        try:
            devices = sd.query_devices()
        except Exception:
            devices = ()
        if not isinstance(devices, dict):
            try:
                device_rows = enumerate(devices)
            except TypeError:
                device_rows = iter(())
            for index, _info in device_rows:
                add(index)
                # Avoid turning one failed shortcut into a long sequence of
                # PortAudio timeouts on hosts that expose many aliases.
                if len(candidates) >= 4:
                    break
        return candidates

    def _open_input_stream_with_fallback(
        self,
        sd,
        decision: InputDeviceDecision,
        callback,
    ) -> tuple[object, int, str, InputDeviceDecision]:
        """Open the chosen microphone and retry other inputs if it cannot start."""
        candidates = self._input_stream_candidates(sd, decision.device)
        if not candidates:
            raise RuntimeError("没有检测到可用麦克风")

        for attempt, candidate in enumerate(candidates):
            stream = None
            first_frame_event = threading.Event()
            try:
                sample_rate = self._resolve_sample_rate(
                    sd,
                    candidate,
                    CONFIGURED_SAMPLE_RATE,
                )
                device_name = self._preflight_input_device(sd, candidate, sample_rate)
                block_size = int(sample_rate * BLOCK_MS / 1000)

                def attempt_callback(indata, frame_count, time_info, status):
                    first_frame_event.set()
                    callback(indata, frame_count, time_info, status)

                stream = sd.InputStream(
                    samplerate=sample_rate,
                    blocksize=block_size,
                    device=candidate,
                    channels=1,
                    dtype="int16",
                    callback=attempt_callback,
                )
                stream.start()
                if not first_frame_event.wait(
                    self._audio_preflight_timeout_ms / 1000.0
                ):
                    raise RuntimeError("麦克风已打开但没有产生音频帧")

                if attempt == 0:
                    selected_decision = decision
                else:
                    safe_name = " ".join(str(device_name or "其他输入设备").split())[:120]
                    message = (
                        f"首选麦克风无法启动，已临时切换到“{safe_name}”；"
                        "保存的设备选择没有改变。"
                        if decision.configured_requested
                        else f"系统默认麦克风无法启动，已临时切换到“{safe_name}”；"
                        "不会修改麦克风配置。"
                    )
                    selected_decision = InputDeviceDecision(
                        device=candidate,
                        name=safe_name,
                        status="runtime_fallback",
                        available=True,
                        configured_requested=decision.configured_requested,
                        configured_available=False,
                        fallback_used=True,
                        message=message,
                    )
                    logger.warning("%s", message)
                return stream, sample_rate, device_name, selected_decision
            except Exception:
                logger.info(
                    "麦克风候选设备启动失败，attempt=%d/%d",
                    attempt + 1,
                    len(candidates),
                )
                if stream is not None:
                    try:
                        stream.stop()
                    except Exception:
                        pass
                    try:
                        stream.close()
                    except Exception:
                        pass
                while not self._audio_queue.empty():
                    try:
                        self._audio_queue.get_nowait()
                    except queue.Empty:
                        break
        raise RuntimeError("所有可用麦克风均无法启动，请检查系统输入设备和权限")

    def _read_schema_from_yaml(self, user_yaml: Path) -> Optional[str]:
        """从指定 user.yaml 读取用户偏好方案"""
        if not user_yaml.exists():
            return None

        try:
            import yaml
            with open(user_yaml, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
            if data and "var" in data:
                return data["var"].get("previously_selected_schema")
        except ImportError:
            # 没有 PyYAML，用简单的正则解析
            import re
            try:
                content = user_yaml.read_text(encoding="utf-8")
                match = re.search(r"previously_selected_schema:\s*(\S+)", content)
                if match:
                    return match.group(1)
            except Exception:
                pass
        except Exception as exc:
            logger.warning("读取 user.yaml 失败: %s", exc)

        return None

    def _get_preferred_rime_schema(self, user_data_dir: Path) -> Optional[str]:
        """Read schema only from the selected Rime source of truth."""
        configured = str(getattr(self._rime_profile, "schema", "") or "").strip()
        return configured or self._read_schema_from_yaml(user_data_dir / "user.yaml")

    # 默认 schema：朙月拼音，librime 自带
    DEFAULT_RIME_SCHEMA = "luna_pinyin"

    def _init_rime_session(self):
        """初始化 Rime Session（懒加载）"""
        if self._rime_session is not None:
            return True

        with self._rime_init_lock:
            if self._rime_session is not None:
                return True

            api = None
            session_id = None
            session = None
            session_tracked = False
            try:
                profile = self._rime_profile
                # Only the resolved profile is used.  In particular, never
                # splice live ~/.config/ibus/rime and ~/.config/vocotype/rime
                # together with runtime symlinks.
                log_dir = profile.log_dir
                log_dir.mkdir(parents=True, exist_ok=True)

                from pyrime.api import Traits, API
                from pyrime.session import Session
                from pyrime.ime import Context

                user_data_dir = profile.user_data_dir
                user_data_dir.mkdir(parents=True, exist_ok=True)
                shared_data_dir = profile.shared_data_dir
                if shared_data_dir is None:
                    logger.error("找不到 Rime 共享数据目录")
                    return False

                # 验证至少有一个 default.yaml 可用（用户或系统）
                if not (user_data_dir / "default.yaml").exists() and \
                   not (shared_data_dir / "default.yaml").exists():
                    logger.error("找不到 Rime 配置文件（用户和系统目录都缺少 default.yaml）")
                    return False

                # pyrime 0.2.3 与当前 .pyi 均按名称传递这两个目录；保持
                # user_data_dir/log_dir 原位，避免把构建数据写入日志目录。
                traits = Traits(
                    shared_data_dir=str(shared_data_dir),
                    user_data_dir=str(user_data_dir),
                    log_dir=str(log_dir),
                    distribution_name="VoCoType",
                    distribution_code_name="vocotype",
                    distribution_version="1.0",
                    app_name="rime.vocotype",
                )

                logger.info("Rime traits: shared=%s, user=%s, log=%s",
                           shared_data_dir, user_data_dir, log_dir)

                # 每个engine实例创建自己的session（避免共享状态问题）
                # Traits.__post_init__ 已完成 setup+initialize，不重复调用
                api = API()
                logger.info("Rime API 创建 (addr=%s)", api.address)
                session_id = api.create_session()

                # 跟踪活跃session（用于调试）
                with self._session_lock:
                    self._active_sessions.add(session_id)
                    session_tracked = True
                    logger.info("Session ID: %s created, active sessions: %d",
                               session_id, len(self._active_sessions))

                # 创建 Session 对象
                session = Session(traits=traits, api=api, id=session_id)

                # 获取当前schema（处理可能的编码问题）
                try:
                    schema = session.get_current_schema()
                    # 如果返回的是字节串，尝试解码
                    if isinstance(schema, bytes):
                        try:
                            schema = schema.decode('utf-8')
                        except UnicodeDecodeError:
                            schema = schema.decode('gbk', errors='ignore')
                    logger.info("Rime Session 已创建，schema: %s", schema)
                except Exception as e:
                    logger.warning("获取当前schema失败: %s，使用默认值", e)
                    schema = None

                # 避免调用 get_schema_list（部分环境可能触发 librime 崩溃）
                preferred_schema = self._get_preferred_rime_schema(user_data_dir)
                if preferred_schema:
                    try:
                        logger.info("尝试使用用户配置的方案: %s", preferred_schema)
                        session.select_schema(preferred_schema)
                    except Exception as exc:
                        logger.warning("选择用户方案失败: %s", exc)
                elif schema in (None, "", ".default"):
                    try:
                        logger.info("使用默认方案: %s", self.DEFAULT_RIME_SCHEMA)
                        session.select_schema(self.DEFAULT_RIME_SCHEMA)
                    except Exception as exc:
                        logger.warning("选择默认方案失败: %s", exc)

                try:
                    logger.info("当前 schema: %s", session.get_current_schema())
                except Exception:
                    pass
                self._rime_session = session
                return True

            except Exception as exc:
                logger.error("初始化 Rime Session 失败: %s", exc)
                if api is not None and session_id is not None:
                    try:
                        api.destroy_session(session_id)
                    except Exception as cleanup_exc:
                        logger.warning("清理失败的 Rime session 失败: %s", cleanup_exc)
                if session_tracked and session_id is not None:
                    with self._session_lock:
                        self._active_sessions.discard(session_id)
                        logger.info("Session ID: %s removed after init failure, active sessions: %d",
                                   session_id, len(self._active_sessions))
                self._rime_session = None
                import traceback
                traceback.print_exc()
                self._rime_enabled = False  # Disable RIME on failure
                return False

    def do_enable(self):
        """引擎启用"""
        self._engine_enabled = True
        # 告知客户端需要 surrounding text（若客户端支持）。
        # IBus C API 文档建议在 enable 阶段调用 get_surrounding_text。
        try:
            self.get_surrounding_text()
        except Exception as exc:
            logger.debug("enable 阶段请求 surrounding text 失败: %s", exc)
        self._log_lifecycle("enable", include_surrounding=self._supports_surrounding_text())

        # Honour the configured preload flag. Model loading stays on the
        # existing background initializer, so typing is not blocked and the
        # first Alt+number dictation no longer pays the full cold-start cost.
        asr_config = self._runtime_config.get("asr", {})
        if isinstance(asr_config, dict) and bool(asr_config.get("preload", True)):
            self._ensure_asr_ready()

    def do_set_capabilities(self, caps):
        """记录客户端能力（用于 surrounding text 调试输出）"""
        previous = self._client_capabilities
        self._client_capabilities = int(caps)
        logger.debug(
            "Lifecycle[capabilities]: old=0x%x[%s] new=0x%x[%s]; %s",
            previous,
            self._format_capabilities(previous),
            self._client_capabilities,
            self._format_capabilities(),
            self._build_lifecycle_context(include_surrounding=False),
        )

    def do_set_content_type(self, purpose, hints):
        """Remember input purpose so AI never reads passwords or PIN fields."""
        self._input_purpose = purpose
        self._input_hints = hints
        if self._typing_input_is_sensitive():
            self._cancel_typing_assistant(clear_ui=True)

    def do_disable(self):
        """引擎禁用时清理资源（IBus不会调用do_destroy）"""
        self._log_lifecycle("disable", include_surrounding=self._supports_surrounding_text())
        self._engine_enabled = False
        self._cancel_typing_assistant(clear_ui=True)

        # 停止录音
        if self._is_recording:
            self._stop_recording()
        else:
            # A previous stop may have timed out while the daemon thread was
            # still unwinding. Always make a best-effort join on disable so a
            # trailing capture worker cannot outlive the engine lifecycle.
            self._stop_audio_capture()
            self._close_voice_status()

        # 清除UI
        self._clear_preedit()
        self.hide_lookup_table()
        self._edit_snapshot = None
        self._destroy_rime_context_session()

        # 释放Rime session（因为IBus不会调用do_destroy）
        if self._rime_session:
            try:
                self._rime_session.clear_composition()
                session_id = self._rime_session.id
                api = self._rime_session.api
                api.destroy_session(session_id)

                # 从活跃session中移除
                with self._session_lock:
                    self._active_sessions.discard(session_id)
                    logger.info("Rime session %s released on disable, active sessions: %d",
                               session_id, len(self._active_sessions))
            except Exception as e:
                logger.warning("Failed to release Rime session: %s", e)
            self._rime_session = None
            self._rime_enabled = self._rime_available  # 重置状态，下次启用时重新初始化

    def do_destroy(self):
        """引擎销毁时清理资源"""
        self._log_lifecycle("destroy", include_surrounding=False)
        self._cancel_typing_assistant(clear_ui=True)

        # 停止录音
        if self._is_recording:
            self._stop_recording()
        else:
            self._stop_audio_capture()
            self._close_voice_status()
        try:
            if not self._dictation_history.flush():
                logger.warning(
                    "语音历史未能完全写入: reason=%s",
                    self._dictation_history.persistence_error() or "timeout",
                )
        except Exception:
            pass
        try:
            self._latency_metrics.flush()
        except Exception:
            pass

        # 关闭音频流
        if self._stream:
            try:
                self._stream.close()
            except Exception:
                pass

        # 释放Rime session
        self._destroy_rime_context_session()
        if self._rime_session:
            try:
                session_id = self._rime_session.id
                api = self._rime_session.api
                api.destroy_session(session_id)

                # 从活跃session中移除
                with self._session_lock:
                    self._active_sessions.discard(session_id)
                    logger.info("Rime session %s destroyed, active sessions: %d",
                               session_id, len(self._active_sessions))
            except Exception as e:
                logger.warning("Failed to destroy Rime session: %s", e)
            self._rime_session = None

    def do_focus_in(self):
        """获得输入焦点"""
        self._focus_generation += 1
        self._has_focus = True
        self._cancel_typing_assistant(clear_ui=True)
        self._log_lifecycle("focus-in", include_surrounding=False)

    def do_focus_out(self):
        """失去输入焦点"""
        self._focus_generation += 1
        self._has_focus = False
        self._cancel_typing_assistant(clear_ui=True)
        self._log_lifecycle("focus-out", include_surrounding=False)
        reset_rime_context = getattr(self, "_reset_rime_context", None)
        if callable(reset_rime_context):
            reset_rime_context()
        # 清除 Rime 组合
        if self._rime_session:
            try:
                self._rime_session.clear_composition()
            except Exception:
                pass
        self._clear_preedit()
        self.hide_lookup_table()

    def do_reset(self):
        """Reset client composition without carrying context to another edit."""
        self._cancel_typing_assistant(clear_ui=True)
        self._reset_rime_context()
        if self._rime_session:
            try:
                self._rime_session.clear_composition()
            except Exception:
                pass
        self._clear_preedit()
        self.hide_lookup_table()

    def _ensure_asr_ready(self):
        """确保共享ASR服务器已初始化（懒加载）"""
        cls = type(self)
        if cls._shared_asr_server is not None and cls._shared_asr_ready.is_set():
            return True

        with cls._shared_asr_lock:
            if cls._shared_asr_server is not None and cls._shared_asr_ready.is_set():
                return True
            if cls._shared_asr_initializing:
                return False
            cls._shared_asr_initializing = True
            cls._shared_asr_init_error = None
            cls._shared_asr_ready.clear()
            cls._shared_asr_generation += 1
            generation = cls._shared_asr_generation

        def init_asr_shared():
            server = None
            try:
                logger.info("开始初始化FunASR（共享实例）...")
                from app.funasr_server import FunASRServer
                server = FunASRServer()
                result = server.initialize()
                if result["success"]:
                    stale = False
                    with cls._shared_asr_lock:
                        if cls._shared_asr_generation != generation:
                            stale = True
                        else:
                            cls._shared_asr_server = server
                            cls._shared_asr_ready.set()
                    if stale:
                        logger.info("忽略退出期间完成的旧 FunASR 初始化 generation=%d", generation)
                        try:
                            server.cleanup()
                        except Exception:
                            logger.debug("清理旧 FunASR 实例失败", exc_info=True)
                    else:
                        logger.info("FunASR共享实例初始化成功")
                else:
                    error_msg = str(result.get("error", "未知错误"))
                    logger.error("FunASR共享实例初始化失败: %s", error_msg)
                    with cls._shared_asr_lock:
                        if cls._shared_asr_generation == generation:
                            cls._shared_asr_server = None
                            cls._shared_asr_init_error = error_msg
                            cls._shared_asr_ready.clear()
                    try:
                        if server is not None:
                            server.cleanup()
                    except Exception:
                        pass
            except Exception as e:
                logger.error("FunASR共享实例初始化异常: %s", e)
                with cls._shared_asr_lock:
                    if cls._shared_asr_generation == generation:
                        cls._shared_asr_server = None
                        cls._shared_asr_init_error = str(e)
                        cls._shared_asr_ready.clear()
                try:
                    if server is not None:
                        server.cleanup()
                except Exception:
                    pass
            finally:
                with cls._shared_asr_lock:
                    if cls._shared_asr_generation == generation:
                        cls._shared_asr_initializing = False

        # 后台初始化
        threading.Thread(target=init_asr_shared, daemon=True).start()
        return False

    @classmethod
    def shutdown_shared_asr(cls):
        """在进程退出时主动释放共享ASR资源"""
        with cls._shared_asr_lock:
            cls._shared_asr_generation += 1
            server = cls._shared_asr_server
            cls._shared_asr_server = None
            cls._shared_asr_initializing = False
            cls._shared_asr_init_error = None
            cls._shared_asr_ready.clear()
        if server is not None:
            try:
                server.cleanup()
                logger.info("FunASR共享实例已释放")
            except Exception as exc:
                logger.warning("释放FunASR共享实例失败: %s", exc)

    def do_process_key_event(self, keyval, keycode, state):
        """处理按键事件"""
        is_release = bool(state & IBus.ModifierType.RELEASE_MASK)
        keyval_int = int(keyval)
        suppressed_releases = getattr(
            self,
            "_typing_suppressed_release_keyvals",
            None,
        )
        if suppressed_releases is None:
            suppressed_releases = set()
            self._typing_suppressed_release_keyvals = suppressed_releases
        if is_release and keyval_int in suppressed_releases:
            suppressed_releases.discard(keyval_int)
            return True
        if not is_release and getattr(self, "_typing_pending", None) is not None:
            disallowed = (
                IBus.ModifierType.SHIFT_MASK
                | IBus.ModifierType.CONTROL_MASK
                | IBus.ModifierType.MOD1_MASK
                | IBus.ModifierType.SUPER_MASK
                | IBus.ModifierType.MOD4_MASK
            )
            if keyval == IBus.KEY_Tab and not bool(state & disallowed):
                suppressed_releases.add(keyval_int)
                self._apply_typing_suggestion()
                return True
            if keyval == IBus.KEY_Escape and not bool(state & disallowed):
                suppressed_releases.add(keyval_int)
                return self._dismiss_typing_suggestion()
            self._cancel_typing_assistant(clear_ui=True)
        elif not is_release and (
            getattr(self, "_typing_timer_id", 0)
            or getattr(
                getattr(self, "_typing_assistant_settings", None),
                "enabled",
                False,
            )
        ):
            # Any new physical key makes a timer or in-flight AI result stale.
            self._cancel_typing_assistant(clear_ui=False)
        logger.debug(
            "Key event: keyval=%s, keycode=%s, state=%s, is_release=%s, F9=%s",
            keyval,
            keycode,
            state,
            is_release,
            self.PTT_KEYVAL,
        )
        if not is_release:
            reset_for_key = getattr(self, "_maybe_reset_rime_context_for_key", None)
            if callable(reset_for_key):
                reset_for_key(int(keyval), int(state))

        # 保留原有的语音编辑和 surrounding 探针入口。
        is_ptt_key = (
            keyval == self.PTT_KEYVAL
            or keycode == self.PTT_FALLBACK_KEYCODE
        )
        ctrl_held = bool(state & self.SURROUNDING_PROBE_CTRL_MASK)
        shift_held = bool(state & IBus.ModifierType.SHIFT_MASK)
        disallowed_mods = (
            IBus.ModifierType.MOD1_MASK
            | IBus.ModifierType.SUPER_MASK
            | IBus.ModifierType.MOD4_MASK
        )
        is_ctrl_edit = (
            is_ptt_key
            and ctrl_held
            and not shift_held
            and not bool(state & disallowed_mods)
        )
        is_ctrl_probe = (
            is_ptt_key
            and ctrl_held
            and shift_held
            and not bool(state & disallowed_mods)
        )

        if is_ctrl_edit:
            if not is_release:
                self._start_voice_edit_recording()
            elif self._is_recording and self._recording_edit_mode:
                self._stop_and_transcribe()
            return True

        if is_ctrl_probe:
            if not is_release:
                self._probe_surrounding_text()
            return True

        # 点按开关：Alt+1 普通、Alt+2 长句、Alt+3 自动回车、
        # Alt+4 Ask AI、Alt+5 语音翻译。
        is_toggle_normal_trigger = self._voice_hotkey_matches(
            self._normal_record_hotkey,
            keyval,
            state,
        )
        is_toggle_long_trigger = self._voice_hotkey_matches(
            self._long_record_hotkey,
            keyval,
            state,
        )
        is_toggle_submit_trigger = self._voice_hotkey_matches(
            self._submit_record_hotkey,
            keyval,
            state,
        )
        is_toggle_ask_trigger = (
            self._assistant_enabled
            and self._voice_hotkey_matches(
                self._ask_record_hotkey,
                keyval,
                state,
            )
        )
        is_toggle_translate_trigger = (
            self._assistant_enabled
            and self._voice_hotkey_matches(
                self._translate_record_hotkey,
                keyval,
                state,
            )
        )
        is_voice_toggle_trigger = (
            is_toggle_normal_trigger
            or is_toggle_long_trigger
            or is_toggle_submit_trigger
            or is_toggle_ask_trigger
            or is_toggle_translate_trigger
        )

        if (
            self._is_recording
            and self._recording_by_toggle
            and keyval in self._voice_toggle_modifier_keyvals
        ):
            self._suppress_voice_toggle_release_until = (
                time.monotonic() + self.VOICE_TOGGLE_RELEASE_SUPPRESS_SEC
            )
            return True

        if not is_release and is_voice_toggle_trigger:
            self._suppress_voice_toggle_release_until = (
                time.monotonic() + self.VOICE_TOGGLE_RELEASE_SUPPRESS_SEC
            )
            keyval_int = int(keyval)
            if keyval_int in self._pressed_voice_toggle_keyvals:
                return True
            self._pressed_voice_toggle_keyvals.add(keyval_int)

        if is_release and keyval in self._voice_toggle_keyvals:
            self._pressed_voice_toggle_keyvals.discard(int(keyval))

        if (
            is_release
            and time.monotonic() < self._suppress_voice_toggle_release_until
            and (
                keyval in self._voice_toggle_keyvals
                or keyval in self._voice_toggle_modifier_keyvals
            )
        ):
            return True

        if is_release and self._is_recording and self._recording_by_toggle:
            if (
                keyval in self._voice_toggle_keyvals
                or keyval in self._voice_toggle_modifier_keyvals
            ):
                return True

        is_trigger_normal = False
        is_trigger_long = False
        is_trigger_submit = False
        is_trigger_ask = False
        is_trigger_translate = False

        if not is_release:
            if is_toggle_normal_trigger:
                is_trigger_normal = True
            elif is_toggle_long_trigger:
                is_trigger_long = True
            elif is_toggle_submit_trigger:
                is_trigger_submit = True
            elif is_toggle_ask_trigger:
                is_trigger_ask = True
            elif is_toggle_translate_trigger:
                is_trigger_translate = True

        is_vocotype_action = (
            is_trigger_normal
            or is_trigger_long
            or is_trigger_submit
            or is_trigger_ask
            or is_trigger_translate
            or (
                is_release
                and (
                    is_toggle_normal_trigger
                    or is_toggle_long_trigger
                    or is_toggle_submit_trigger
                    or is_toggle_ask_trigger
                    or is_toggle_translate_trigger
                )
            )
        )

        if not is_vocotype_action:
            if self._is_ibus_switch_hotkey(keyval, state):
                return False
            return self._forward_key_to_rime(keyval, keycode, state)

        if not is_release:
            if self._is_recording:
                self._stop_and_transcribe()
                self._recording_by_toggle = False
            else:
                self._recording_by_toggle = True
                if is_trigger_ask:
                    self._start_voice_assistant_recording("ask")
                elif is_trigger_translate:
                    self._start_voice_assistant_recording("translate")
                else:
                    self._start_recording(
                        long_mode=is_trigger_long,
                        auto_submit=is_trigger_submit,
                    )
                if not self._is_recording:
                    self._recording_by_toggle = False
            return True
        else:
            if self._is_recording and not self._recording_by_toggle:
                self._stop_and_transcribe()
            return True

    def _supports_surrounding_text(self) -> bool:
        return bool(self._client_capabilities & int(IBus.Capabilite.SURROUNDING_TEXT))

    def _is_engine_active(self) -> bool:
        """是否仍是当前活跃输入法引擎（避免切换输入法后误上屏）"""
        return bool(self._engine_enabled and self._has_focus)

    def _clear_auxiliary_text(self):
        try:
            self.hide_auxiliary_text()
        except Exception:
            pass
        return False

    def _update_auxiliary_status(self, text: str):
        try:
            aux = IBus.Text.new_from_string(text)
            self.update_auxiliary_text(aux, True)
        except Exception as exc:
            logger.debug("更新辅助状态失败: %s", exc)

    def _clear_input_preedit(self) -> None:
        """Clear only client preedit; external recording state is unaffected."""
        try:
            self.update_preedit_text(IBus.Text.new_from_string(""), 0, False)
        except Exception as exc:
            logger.debug("清除输入框预编辑状态失败: %s", exc)

    def _show_voice_status(
        self,
        summary: str,
        body: str = "",
        fallback: str = "",
        session_id: Optional[int] = None,
    ) -> bool:
        """Show recording progress outside the client input widget."""
        status_session_id = (
            self._voice_session_id if session_id is None else int(session_id)
        )
        controller = getattr(self, "_voice_session_controller", None)
        if status_session_id != self._voice_session_id:
            return False
        if controller is not None and controller.state is not None:
            if not controller.is_current(status_session_id):
                return False
        self._voice_status_generation += 1
        if controller is not None:
            controller.transition(
                status_session_id,
                controller.phase_for_summary(summary),
            )
        self._clear_input_preedit()
        if self._status_indicator.show(
            summary,
            body,
            session_id=status_session_id,
            sequence=self._voice_status_generation,
        ):
            self._clear_auxiliary_text()
        else:
            self._update_auxiliary_status(fallback or summary)
        return False

    def _run_voice_session_callback(self, session_id: int, callback, *args):
        """Run a background result only while its recording session is current."""
        if not self._is_voice_session_current(session_id):
            logger.debug(
                "忽略过期语音会话回调: callback=%s session=%s current=%s",
                getattr(callback, "__name__", repr(callback)),
                session_id,
                self._voice_session_id,
            )
            return False
        return callback(*args)

    def _is_voice_session_current(self, session_id: int) -> bool:
        """Return whether background work still belongs to the live session."""
        controller = getattr(self, "_voice_session_controller", None)
        return bool(
            int(session_id) == self._voice_session_id
            and (
                controller is None
                or controller.is_current(session_id)
            )
        )

    def _close_voice_status(self, expected_generation: Optional[int] = None) -> bool:
        if (
            expected_generation is not None
            and int(expected_generation) != self._voice_status_generation
        ):
            return False
        self._voice_status_generation += 1
        controller = getattr(self, "_voice_session_controller", None)
        if controller is not None:
            controller.transition(self._voice_session_id, "idle")
        self._status_indicator.close(
            session_id=self._voice_session_id,
            sequence=self._voice_status_generation,
        )
        self._clear_auxiliary_text()
        self._clear_input_preedit()
        return False

    def _schedule_voice_status_close(self, timeout_ms: int) -> None:
        generation = self._voice_status_generation
        GLib.timeout_add(
            max(1, int(timeout_ms)),
            self._close_voice_status,
            generation,
        )

    def _show_nonintrusive_error(self, error: str, timeout_ms: int = 2000) -> bool:
        self._show_voice_status(
            "⚠️ 操作未完成",
            error,
            f"⚠️ {error}",
        )
        self._schedule_voice_status_close(timeout_ms)
        return False

    def _show_runtime_error(self, error: str, timeout_ms: int = 2600) -> bool:
        """Show an engine-level error even when no voice session is current."""
        self._voice_status_generation += 1
        summary = "⚠️ 操作未完成"
        if self._status_indicator.show(
            summary,
            error,
            session_id=self._voice_session_id,
            sequence=self._voice_status_generation,
        ):
            self._clear_auxiliary_text()
        else:
            self._update_auxiliary_status(f"⚠️ {error}")
        GLib.timeout_add(timeout_ms, self._close_voice_status, self._voice_status_generation)
        return False

    def _build_edit_env_status(self, snapshot: Optional[SurroundingSnapshot]) -> str:
        has_sur = int(self._supports_surrounding_text())
        if self._replace_capability_state == "supported":
            replace_flag = "del=ok"
        elif self._replace_capability_state == "unsupported":
            replace_flag = "del=no"
        else:
            replace_flag = "del=?"
        sel_len = 0
        if snapshot is not None:
            sel_len = max(0, abs(int(snapshot.cursor_pos) - int(snapshot.anchor_pos)))
        active = int(self._is_engine_active())
        return f"🎤 编辑中({replace_flag} sur={has_sur} sel={sel_len} active={active})"

    def _capture_surrounding_snapshot(self) -> tuple[Optional[SurroundingSnapshot], str]:
        if not self._supports_surrounding_text():
            return None, "当前输入框不支持获取输入内容"

        try:
            ibus_text, cursor_pos, anchor_pos = self.get_surrounding_text()
            surrounding = ibus_text.get_text() if ibus_text else ""
        except Exception as exc:
            logger.warning("读取 surrounding text 失败: %s", exc)
            return None, "当前输入框不支持获取输入内容"

        text_len = len(surrounding)
        cursor = max(0, min(int(cursor_pos), text_len))
        anchor = max(0, min(int(anchor_pos), text_len))

        selected = ""
        if anchor != cursor:
            sel_start, sel_end = sorted((anchor, cursor))
            selected = surrounding[sel_start:sel_end]

        return (
            SurroundingSnapshot(
                text=surrounding,
                cursor_pos=cursor,
                anchor_pos=anchor,
                selected_text=selected,
            ),
            "",
        )

    def _start_voice_edit_recording(self):
        """Ctrl+F9: 开始语音编辑（先验证 surrounding 能力）"""
        if self._is_recording:
            return

        if not self._is_engine_active():
            self._show_nonintrusive_error("当前输入法未激活，已取消编辑")
            return

        if not self._slm_polisher.enabled:
            self._show_nonintrusive_error("SLM 未启用，无法语音编辑")
            return

        snapshot, error = self._capture_surrounding_snapshot()
        if snapshot is None:
            self._show_nonintrusive_error(error or "当前输入框不支持获取输入内容")
            return

        self._edit_snapshot = snapshot
        self._start_recording(edit_mode=True)

    def _start_voice_assistant_recording(self, mode: str) -> bool:
        """Start Ask AI or spoken-translation recording."""

        normalized_mode = str(mode or "").strip().lower()
        if normalized_mode not in {"ask", "translate"}:
            return False
        if self._is_recording:
            return False
        if not self._assistant_enabled:
            self._show_nonintrusive_error("AI 助手模式尚未启用")
            return False
        if not self._is_engine_active():
            self._show_nonintrusive_error("当前输入法未激活，已取消 AI 操作")
            return False
        if not self._slm_polisher.enabled:
            self._show_nonintrusive_error("SLM 未启用，无法使用 AI 助手")
            return False

        snapshot: Optional[SurroundingSnapshot] = None
        if normalized_mode == "translate":
            # If the client exposes surrounding text, remember an optional
            # selection. With a selection Alt+5 translates the selected text;
            # without one it translates the spoken transcript as before.
            snapshot, _ = self._capture_surrounding_snapshot()
            if snapshot is not None and not snapshot.selected_text:
                snapshot = None
        elif normalized_mode == "ask":
            # Selection is optional by default: with one, spoken text is an
            # instruction for the selection; without one, spoken text is a
            # direct question and the answer is inserted at the cursor.
            snapshot, _ = self._capture_surrounding_snapshot()
            if self._assistant_ask_requires_selection and (
                snapshot is None or not snapshot.selected_text
            ):
                self._show_nonintrusive_error("请先选中文字，再使用 Ask AI")
                return False
            if snapshot is not None and not snapshot.selected_text:
                snapshot = None
            source_text = snapshot.selected_text if snapshot is not None else ""
            if source_text and len(source_text) > self._assistant_max_source_chars:
                self._show_nonintrusive_error(
                    f"选中文字过长，请控制在 {self._assistant_max_source_chars} 字以内"
                )
                return False

        self._assistant_snapshot = snapshot
        self._start_recording(assistant_mode=normalized_mode)
        return self._is_recording

    def _show_hint(self, text: str, timeout_ms: int = 1600) -> bool:
        """短暂显示提示，不改写输入框正文"""
        self._show_voice_status("✅ 已完成", text, f"✅ {text}")
        self._schedule_voice_status_close(timeout_ms)
        return False

    @staticmethod
    def _prepare_ask_request(
        transcript: str,
        snapshot: Optional[SurroundingSnapshot],
    ) -> tuple[str, str, bool]:
        """Build an Ask AI request for selection editing or direct Q&A."""

        spoken_text = str(transcript or "").strip()
        if snapshot is not None and snapshot.selected_text:
            return snapshot.selected_text, spoken_text, True
        return (
            spoken_text,
            "直接回答这个问题。回答应准确、简洁、可以直接插入当前输入框，不要复述问题。",
            False,
        )

    @staticmethod
    def _parse_count_from_command(cmd: str) -> int:
        """从命令中解析重复次数，默认 1，最大 20。"""
        digit_match = re.search(r"(\d+)", cmd)
        if digit_match:
            return max(1, min(20, int(digit_match.group(1))))

        cn_map = {
            "一": 1,
            "二": 2,
            "两": 2,
            "三": 3,
            "四": 4,
            "五": 5,
            "六": 6,
            "七": 7,
            "八": 8,
            "九": 9,
            "十": 10,
        }
        for ch, value in cn_map.items():
            if ch in cmd:
                return value
        return 1

    @staticmethod
    def _normalize_voice_command(command: str) -> str:
        cmd = " ".join((command or "").strip().split())
        if not cmd:
            return ""
        cmd = re.sub(r"^(?:请|麻烦|帮我|帮忙)\s*", "", cmd)
        cmd = re.sub(r"(一下子?|吧)$", "", cmd)
        cmd = re.sub(r"[。！？!?，,；;：:]+$", "", cmd)
        return cmd.strip()

    @staticmethod
    def _parse_translation_target(command: str) -> str:
        """Extract an optional target from phrases like “翻译成英文”."""

        normalized = " ".join(str(command or "").strip().split())
        normalized = re.sub(r"[。！？!?，,；;：:]+$", "", normalized).strip()
        patterns = (
            r"^(?:请|帮我|帮忙)?\s*(?:把它|把这段)?\s*翻译(?:一下)?\s*(?:成|为|到)\s*(.+)$",
            r"^(?:please\s+)?translate\s+to\s+(.+)$",
        )
        for pattern in patterns:
            match = re.match(pattern, normalized, flags=re.IGNORECASE)
            if not match:
                continue
            target = str(match.group(1) or "").strip().strip("“”\"'")
            target = re.sub(r"(?:语言|版本)$", "", target).strip()
            if target and len(target) <= 80:
                return target
        return ""

    def _rewrite_insert_generation_instruction(self, command: str) -> str:
        """将“输入/写一段/生成一段 ...”重写为可执行的编辑指令。"""
        cmd = self._normalize_voice_command(command)
        if not cmd:
            return ""

        match = re.match(
            r"^(?:输入|写|写一段|生成|生成一段|来一段)\s*(.+)\s*$",
            cmd,
        )
        if not match:
            return ""

        request = self._strip_command_quotes(match.group(1))
        if not request:
            return ""

        return (
            "请按以下要求生成并插入文本："
            f"{request}。"
            "将生成结果插入到当前光标位置；如果当前有选中文本，则替换选中内容。"
            "除插入/替换位置外，不要改动任何其他文本。"
            "只输出编辑后的完整输入框文本。"
        )

    def _keycode_for_keyval(self, keyval: int) -> int:
        return int(self._KEYCODE_HINTS.get(int(keyval), 0))

    def _key_events(
        self,
        keyval: int,
        *,
        state: int = 0,
        repeat: int = 1,
        keycode: Optional[int] = None,
    ) -> tuple[tuple[int, int, int], ...]:
        events: list[tuple[int, int, int]] = []
        count = max(1, min(20, int(repeat)))
        resolved_keycode = self._keycode_for_keyval(keyval) if keycode is None else int(keycode)
        for _ in range(count):
            events.append((int(keyval), resolved_keycode, int(state)))
        return tuple(events)

    def _run_key_events(self, events: tuple[tuple[int, int, int], ...], hint: str = "") -> bool:
        """在主线程执行导航/选区按键序列。"""
        if not self._is_engine_active():
            self._show_nonintrusive_error("当前输入法未激活，已取消导航")
            return False

        if not events:
            if hint:
                self._show_hint(hint)
            return False

        try:
            release_mask = int(IBus.ModifierType.RELEASE_MASK)
            logger.info("执行导航按键序列: %s", events)
            for keyval, keycode, state in events:
                pressed_state = int(state)
                self.forward_key_event(int(keyval), int(keycode), pressed_state)
                self.forward_key_event(int(keyval), int(keycode), pressed_state | release_mask)
            if hint:
                self._show_hint(hint)
            return False
        except Exception as exc:
            logger.warning("导航按键下发失败: %s", exc)
            self._show_nonintrusive_error("当前输入框不支持导航命令")
            return False

    def _push_undo_state(self, text: str) -> None:
        if self._edit_undo_stack and self._edit_undo_stack[-1] == text:
            return
        self._edit_undo_stack.append(text)
        if len(self._edit_undo_stack) > self.EDIT_HISTORY_LIMIT:
            self._edit_undo_stack.pop(0)
        self._edit_redo_stack.clear()

    @staticmethod
    def _strip_command_quotes(text: str) -> str:
        return str(text or "").strip().strip("“”\"'")

    @staticmethod
    def _predict_commit_result(snapshot: SurroundingSnapshot, payload: str) -> str:
        """预测 commit_text 后的 surrounding 文本（用于撤销分流判断）。"""
        text = snapshot.text or ""
        cursor = max(0, min(int(snapshot.cursor_pos), len(text)))
        anchor = max(0, min(int(snapshot.anchor_pos), len(text)))
        sel_start, sel_end = sorted((anchor, cursor))
        if sel_end > sel_start:
            return text[:sel_start] + payload + text[sel_end:]
        return text[:cursor] + payload + text[cursor:]

    @staticmethod
    def _sentence_spans(text: str) -> list[tuple[int, int]]:
        if not text:
            return []
        delimiters = set("。！？!?；;.\n")
        spans: list[tuple[int, int]] = []
        start = 0
        for idx, ch in enumerate(text):
            if ch in delimiters:
                end = idx + 1
                if end > start:
                    spans.append((start, end))
                start = end
        if start < len(text):
            spans.append((start, len(text)))
        return spans

    @staticmethod
    def _locate_sentence_index(spans: list[tuple[int, int]], cursor_pos: int) -> int:
        if not spans:
            return -1
        cursor = max(0, cursor_pos)
        for idx, (seg_start, seg_end) in enumerate(spans):
            if seg_start <= cursor <= seg_end:
                return idx
        return len(spans) - 1

    def _apply_direct_edit_command(
        self,
        snapshot: SurroundingSnapshot,
        instruction: str,
    ) -> DirectEditResult:
        """优先处理高频、确定性语音编辑命令。"""
        cmd = self._normalize_voice_command(instruction)
        if not cmd:
            return DirectEditResult(False)

        text = snapshot.text
        cursor = snapshot.cursor_pos
        anchor = snapshot.anchor_pos
        lower_cmd = cmd.lower()

        if lower_cmd in {
            "显示上下文",
            "显示上下文信息",
            "输出上下文",
            "输出上下文信息",
            "显示surrounding信息",
            "输出surrounding信息",
            "surrounding info",
            "context info",
        }:
            current_sentence, previous_sentence = self._extract_sentence_window(text, cursor)
            report = (
                "[VT-SURR "
                f"cap={int(self._supports_surrounding_text())} "
                f"active={int(self._is_engine_active())} "
                f"del={self._replace_capability_state} "
                f"len={len(text)} cursor={cursor} anchor={anchor} "
                f"prev='{self._clip_probe_text(previous_sentence)}' "
                f"cur='{self._clip_probe_text(current_sentence)}' "
                f"sel='{self._clip_probe_text(snapshot.selected_text)}' "
                f"all='{self._clip_probe_text(text, 120)}'"
                "]"
            )
            return DirectEditResult(
                handled=True,
                mode="commit_only",
                new_text=report,
                record_history=True,
                hint="已输出上下文信息",
            )

        sel_start, sel_end = sorted((anchor, cursor))
        selected_text = text[sel_start:sel_end] if sel_end > sel_start else ""

        if lower_cmd in {
            "重复上一条语音",
            "输入上一条语音",
            "粘贴上一条语音",
            "插入上一条语音",
            "repeat last dictation",
        }:
            previous_dictation = self._dictation_history.latest()
            if not previous_dictation:
                return DirectEditResult(
                    True,
                    text,
                    record_history=False,
                    hint="没有可重复的语音记录",
                )
            if sel_end > sel_start:
                merged = text[:sel_start] + previous_dictation + text[sel_end:]
            else:
                merged = text[:cursor] + previous_dictation + text[cursor:]
            return DirectEditResult(
                True,
                merged,
                record_history=True,
                hint="已插入上一条语音",
            )

        if lower_cmd in {"撤销", "撤回", "撤销修改", "撤销上一步", "undo"}:
            can_internal_undo = (
                bool(self._edit_undo_stack)
                and self._last_text_change_source == "voice_edit"
                and self._last_internal_edit_text == text
            )
            if can_internal_undo:
                previous = self._edit_undo_stack.pop()
                self._edit_redo_stack.append(text)
                if len(self._edit_redo_stack) > self.EDIT_HISTORY_LIMIT:
                    self._edit_redo_stack.pop(0)
                return DirectEditResult(True, previous, record_history=False, hint="已撤销语音编辑")

            self._last_text_change_source = "app_commit"
            self._last_internal_edit_text = None
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(
                    IBus.KEY_z,
                    state=int(IBus.ModifierType.CONTROL_MASK),
                ),
                record_history=False,
                hint="已发送应用撤销",
            )

        if lower_cmd in {"重做", "恢复", "redo"}:
            can_internal_redo = (
                bool(self._edit_redo_stack)
                and self._last_text_change_source == "voice_edit"
                and self._last_internal_edit_text == text
            )
            if can_internal_redo:
                recovered = self._edit_redo_stack.pop()
                self._edit_undo_stack.append(text)
                if len(self._edit_undo_stack) > self.EDIT_HISTORY_LIMIT:
                    self._edit_undo_stack.pop(0)
                return DirectEditResult(True, recovered, record_history=False, hint="已重做语音编辑")

            self._last_text_change_source = "app_commit"
            self._last_internal_edit_text = None
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(
                    IBus.KEY_z,
                    state=int(IBus.ModifierType.CONTROL_MASK | IBus.ModifierType.SHIFT_MASK),
                ),
                record_history=False,
                hint="已发送应用重做",
            )

        if lower_cmd in {"复制全部", "复制全文", "copy all"}:
            self._voice_clipboard = text
            return DirectEditResult(True, text, record_history=False, hint="已复制全文")

        if lower_cmd in {"复制选中", "复制选中内容", "copy that"}:
            if not selected_text:
                return DirectEditResult(True, text, record_history=False, hint="当前没有选中内容")
            self._voice_clipboard = selected_text
            return DirectEditResult(True, text, record_history=False, hint="已复制选中内容")

        if lower_cmd in {"剪切全部", "剪切全文", "cut all"}:
            self._voice_clipboard = text
            return DirectEditResult(True, "", record_history=True, hint="已剪切全文")

        if lower_cmd in {"剪切选中", "剪切选中内容", "cut that"}:
            if not selected_text:
                return DirectEditResult(True, text, record_history=False, hint="当前没有选中内容")
            self._voice_clipboard = selected_text
            return DirectEditResult(
                True,
                text[:sel_start] + text[sel_end:],
                record_history=True,
                hint="已剪切选中内容",
            )

        if lower_cmd in {"粘贴", "贴上", "paste"}:
            if not self._voice_clipboard:
                return DirectEditResult(True, text, record_history=False, hint="剪贴板为空")
            if sel_end > sel_start:
                merged = text[:sel_start] + self._voice_clipboard + text[sel_end:]
            else:
                merged = text[:cursor] + self._voice_clipboard + text[cursor:]
            return DirectEditResult(True, merged, record_history=True, hint="已粘贴")

        if lower_cmd in {"清空", "清空输入框", "删除全部", "删掉全部", "全选删除"}:
            return DirectEditResult(True, "", record_history=True, hint="已清空")

        if lower_cmd in {"删除选中", "删除选中内容"}:
            if not selected_text:
                return DirectEditResult(True, text, record_history=False, hint="当前没有选中内容")
            return DirectEditResult(
                True,
                text[:sel_start] + text[sel_end:],
                record_history=True,
                hint="已删除选中内容",
            )

        if lower_cmd in {"删除当前句", "删掉当前句"}:
            spans = self._sentence_spans(text)
            idx = self._locate_sentence_index(spans, cursor)
            if idx < 0:
                return DirectEditResult(True, text, record_history=False, hint="未找到当前句")
            start, end = spans[idx]
            return DirectEditResult(True, text[:start] + text[end:], record_history=True, hint="已删除当前句")

        if lower_cmd in {"删除上一句", "删掉上一句"}:
            spans = self._sentence_spans(text)
            idx = self._locate_sentence_index(spans, cursor)
            if idx <= 0:
                return DirectEditResult(True, text, record_history=False, hint="没有上一句可删除")
            start, end = spans[idx - 1]
            return DirectEditResult(True, text[:start] + text[end:], record_history=True, hint="已删除上一句")

        replace_match = re.match(
            r"^(?:把|将)\s*(.+?)\s*(?:改成|改为|替换成|替换为)\s*(.+)\s*$",
            cmd,
        )
        if replace_match:
            old = self._strip_command_quotes(replace_match.group(1))
            new = self._strip_command_quotes(replace_match.group(2))
            if not old:
                return DirectEditResult(True, text, record_history=False, hint="替换目标为空")
            if old not in text:
                return DirectEditResult(True, text, record_history=False, hint=f"未找到“{old}”")
            return DirectEditResult(
                True,
                text.replace(old, new, 1),
                record_history=True,
                hint="已替换",
            )

        insert_before_match = re.match(r"^在\s*(.+?)\s*(?:前面|前)\s*插入\s*(.+)\s*$", cmd)
        if insert_before_match:
            marker = self._strip_command_quotes(insert_before_match.group(1))
            payload = self._strip_command_quotes(insert_before_match.group(2))
            idx = text.find(marker)
            if idx < 0:
                return DirectEditResult(True, text, record_history=False, hint=f"未找到“{marker}”")
            return DirectEditResult(True, text[:idx] + payload + text[idx:], record_history=True, hint="已插入")

        insert_after_match = re.match(r"^在\s*(.+?)\s*(?:后面|后)\s*插入\s*(.+)\s*$", cmd)
        if insert_after_match:
            marker = self._strip_command_quotes(insert_after_match.group(1))
            payload = self._strip_command_quotes(insert_after_match.group(2))
            idx = text.find(marker)
            if idx < 0:
                return DirectEditResult(True, text, record_history=False, hint=f"未找到“{marker}”")
            end = idx + len(marker)
            return DirectEditResult(True, text[:end] + payload + text[end:], record_history=True, hint="已插入")

        prepend_match = re.match(r"^(?:在)?(?:开头|最前面)(?:插入|添加|加上)\s*(.+)\s*$", cmd)
        if prepend_match:
            payload = self._strip_command_quotes(prepend_match.group(1))
            return DirectEditResult(True, payload + text, record_history=True, hint="已在开头插入")

        append_match = re.match(r"^(?:在)?(?:结尾|末尾|最后)(?:插入|添加|加上|追加)\s*(.+)\s*$", cmd)
        if append_match:
            payload = self._strip_command_quotes(append_match.group(1))
            return DirectEditResult(True, text + payload, record_history=True, hint="已在结尾插入")

        append_simple_match = re.match(r"^(?:追加|添加|加上)\s*(.+)\s*$", cmd)
        if append_simple_match:
            payload = self._strip_command_quotes(append_simple_match.group(1))
            return DirectEditResult(True, text + payload, record_history=True, hint="已追加")

        punct_match = re.match(r"^(?:加|插入)\s*(句号|逗号|问号|感叹号|冒号|分号|引号)\s*$", cmd)
        if punct_match:
            punct = self._PUNCTUATION_MAP.get(punct_match.group(1), "")
            if punct:
                return DirectEditResult(True, text + punct, record_history=True, hint="已添加标点")

        if lower_cmd in {"全部大写", "全大写", "uppercase"}:
            return DirectEditResult(True, text.upper(), record_history=True, hint="已转为大写")
        if lower_cmd in {"全部小写", "全小写", "lowercase"}:
            return DirectEditResult(True, text.lower(), record_history=True, hint="已转为小写")
        if lower_cmd in {"首字母大写", "标题格式", "title case"}:
            return DirectEditResult(True, text.title(), record_history=True, hint="已转为首字母大写")
        if lower_cmd in {"加粗", "加粗选中", "bold", "bold that"}:
            if sel_end > sel_start:
                styled = text[:sel_start] + f"**{selected_text}**" + text[sel_end:]
            else:
                styled = f"**{text}**"
            return DirectEditResult(True, styled, record_history=True, hint="已加粗")
        if lower_cmd in {"斜体", "斜体选中", "italic", "italicize"}:
            if sel_end > sel_start:
                styled = text[:sel_start] + f"*{selected_text}*" + text[sel_end:]
            else:
                styled = f"*{text}*"
            return DirectEditResult(True, styled, record_history=True, hint="已设为斜体")

        delete_match = re.match(r"^(?:删除|删掉|去掉)\s*(.+)\s*$", cmd)
        if delete_match:
            target = self._strip_command_quotes(delete_match.group(1))
            if target in {"当前句", "上一句", "全部", "选中内容", "选中"}:
                return DirectEditResult(False)
            if target and target in text:
                return DirectEditResult(
                    True,
                    text.replace(target, "", 1),
                    record_history=True,
                    hint="已删除",
                )
            return DirectEditResult(True, text, record_history=False, hint=f"未找到“{target}”")

        count = self._parse_count_from_command(cmd)
        if lower_cmd in {"全选", "选中全部", "select all"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(
                    IBus.KEY_a,
                    state=int(IBus.ModifierType.CONTROL_MASK),
                ),
                record_history=False,
                hint="已全选",
            )

        if lower_cmd in {"移动到开头", "跳到开头", "到开头", "行首", "到行首", "移动到行首"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(IBus.KEY_Home),
                record_history=False,
                hint="已移动到开头",
            )
        if lower_cmd in {"移动到结尾", "跳到结尾", "到结尾", "行尾", "到行尾", "移动到行尾"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(IBus.KEY_End),
                record_history=False,
                hint="已移动到结尾",
            )
        if lower_cmd in {"段首", "到段首", "移动到段首"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(
                    IBus.KEY_Up,
                    state=int(IBus.ModifierType.CONTROL_MASK),
                ),
                record_history=False,
                hint="已尝试移动到段首",
            )
        if lower_cmd in {"段尾", "到段尾", "移动到段尾"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(
                    IBus.KEY_Down,
                    state=int(IBus.ModifierType.CONTROL_MASK),
                ),
                record_history=False,
                hint="已尝试移动到段尾",
            )

        if re.match(r"^(?:向|往)?左(?:移|移动)?(?:\s*\d+|\s*[一二两三四五六七八九十])?(?:次|个字|个字符)?$", cmd) or lower_cmd in {"左移", "向左"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(IBus.KEY_Left, repeat=count),
                record_history=False,
                hint=f"已左移{count}次",
            )
        if re.match(r"^(?:向|往)?右(?:移|移动)?(?:\s*\d+|\s*[一二两三四五六七八九十])?(?:次|个字|个字符)?$", cmd) or lower_cmd in {"右移", "向右"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(IBus.KEY_Right, repeat=count),
                record_history=False,
                hint=f"已右移{count}次",
            )

        if lower_cmd in {"下一个词", "到下一个词", "移动到下一个词", "next word"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(
                    IBus.KEY_Right,
                    state=int(IBus.ModifierType.CONTROL_MASK),
                    repeat=count,
                ),
                record_history=False,
                hint="已移动到下一个词",
            )
        if lower_cmd in {"上一个词", "到上一个词", "移动到上一个词", "previous word"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(
                    IBus.KEY_Left,
                    state=int(IBus.ModifierType.CONTROL_MASK),
                    repeat=count,
                ),
                record_history=False,
                hint="已移动到上一个词",
            )

        if lower_cmd in {"选中下一个词", "选择下一个词"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(
                    IBus.KEY_Right,
                    state=int(IBus.ModifierType.CONTROL_MASK | IBus.ModifierType.SHIFT_MASK),
                    repeat=count,
                ),
                record_history=False,
                hint="已尝试选中下一个词",
            )
        if lower_cmd in {"选中上一个词", "选择上一个词"}:
            return DirectEditResult(
                handled=True,
                mode="key_events",
                key_events=self._key_events(
                    IBus.KEY_Left,
                    state=int(IBus.ModifierType.CONTROL_MASK | IBus.ModifierType.SHIFT_MASK),
                    repeat=count,
                ),
                record_history=False,
                hint="已尝试选中上一个词",
            )

        return DirectEditResult(False)

    def _replace_surrounding_text(
        self,
        new_text: str,
        original_text: str,
        cursor_pos: int,
        record_history: bool = True,
        hint: str = "",
    ) -> bool:
        """用新文本替换当前 surrounding 区域"""
        try:
            if not self._is_engine_active():
                self._show_nonintrusive_error("当前输入法未激活，已取消上屏")
                return False

            # 防止录音期间用户继续编辑导致替换错位。
            live_text_obj, live_cursor, _ = self.get_surrounding_text()
            live_text = live_text_obj.get_text() if live_text_obj else ""
            if live_text != original_text or int(live_cursor) != int(cursor_pos):
                self._show_nonintrusive_error("输入框内容已变化，请重试")
                return False

            if new_text == original_text:
                if hint:
                    self._show_hint(hint)
                else:
                    self._clear_preedit()
                return False

            original_len = len(original_text)
            safe_cursor = max(0, min(int(cursor_pos), int(original_len)))
            safe_len = max(0, int(original_len))
            self.delete_surrounding_text(-safe_cursor, safe_len)
            GLib.timeout_add(
                40,
                self._finalize_surrounding_replace,
                new_text,
                original_text,
                int(cursor_pos),
                int(record_history),
                hint,
                4,
            )
            return False
        except Exception as exc:
            logger.warning("替换 surrounding text 失败: %s", exc)
            self._replace_capability_state = "unsupported"
            self._show_nonintrusive_error("当前输入框不支持替换文本")
            return False

    def _finalize_surrounding_replace(
        self,
        new_text: str,
        original_text: str,
        cursor_pos: int,
        record_history_int: int,
        hint: str,
        retries_left: int,
    ) -> bool:
        """删除后确认文本确实发生变化，再提交新文本，避免“删除失败 + 重复插入”"""
        try:
            if not self._is_engine_active():
                self._show_nonintrusive_error("当前输入法未激活，已取消上屏")
                return False

            live_text_obj, live_cursor, _ = self.get_surrounding_text()
            live_text = live_text_obj.get_text() if live_text_obj else ""
            unchanged = (
                original_text
                and live_text == original_text
                and int(live_cursor) == int(cursor_pos)
            )

            if unchanged and retries_left > 0:
                GLib.timeout_add(
                    40,
                    self._finalize_surrounding_replace,
                    new_text,
                    original_text,
                    int(cursor_pos),
                    int(record_history_int),
                    hint,
                    int(retries_left - 1),
                )
                return False

            if unchanged:
                self._replace_capability_state = "unsupported"
                self._show_nonintrusive_error("当前输入框不支持替换文本")
                return False

            self._replace_capability_state = "supported"
            if bool(record_history_int):
                self._push_undo_state(original_text)
            self._last_internal_edit_text = new_text
            self._commit_text(new_text, "voice_edit")
            if hint:
                GLib.timeout_add(30, self._show_hint, hint, 1200)
            return False
        except Exception as exc:
            logger.warning("确认替换结果失败: %s", exc)
            self._replace_capability_state = "unsupported"
            self._show_nonintrusive_error("当前输入框不支持替换文本")
            return False

    def _typing_input_is_sensitive(self) -> bool:
        purpose = self._input_purpose
        sensitive_names = ("PASSWORD", "PIN")
        for name in sensitive_names:
            value = getattr(IBus.InputPurpose, name, None)
            if value is not None and purpose == value:
                return True
        hints = int(self._input_hints or 0)
        for name in ("PRIVATE", "HIDDEN_TEXT"):
            value = getattr(IBus.InputHints, name, None)
            if value is not None and bool(hints & int(value)):
                return True
        terminal = getattr(IBus.InputPurpose, "TERMINAL", None)
        return bool(
            self._typing_assistant_settings.skip_terminal
            and terminal is not None
            and purpose == terminal
        )

    def _cancel_typing_assistant(self, *, clear_ui: bool = True) -> None:
        """Invalidate pending/timer/background typing work without blocking."""

        self._typing_generation += 1
        timer_id = int(self._typing_timer_id or 0)
        self._typing_timer_id = 0
        if timer_id:
            try:
                GLib.source_remove(timer_id)
            except Exception:
                pass
        self._typing_pending = None
        if clear_ui:
            self._clear_auxiliary_text()

    def _schedule_typing_correction(self, committed_text: str) -> None:
        settings = self._typing_assistant_settings
        if (
            not settings.enabled
            or not self._slm_polisher.enabled
            or not self._is_engine_active()
            or not self._supports_surrounding_text()
            or self._typing_input_is_sensitive()
            or getattr(self, "_replace_capability_state", "unknown") == "unsupported"
        ):
            return

        self._cancel_typing_assistant(clear_ui=True)
        generation = self._typing_generation
        focus_generation = self._focus_generation
        delay_ms = (
            settings.punctuation_idle_ms
            if is_sentence_closing_commit(committed_text)
            else settings.idle_ms
        )
        self._typing_timer_id = GLib.timeout_add(
            delay_ms,
            self._begin_typing_correction,
            generation,
            focus_generation,
        )

    def _begin_typing_correction(
        self,
        generation: int,
        focus_generation: int,
    ) -> bool:
        self._typing_timer_id = 0
        settings = self._typing_assistant_settings
        if (
            generation != self._typing_generation
            or focus_generation != self._focus_generation
            or not self._is_engine_active()
            or getattr(self, "_replace_capability_state", "unknown") == "unsupported"
            or self._typing_input_is_sensitive()
            or self._typing_request_active
        ):
            return False

        snapshot, _ = self._capture_surrounding_snapshot()
        if snapshot is None or snapshot.cursor_pos != snapshot.anchor_pos:
            return False
        window = sentence_window_before_cursor(
            snapshot.text,
            snapshot.cursor_pos,
            max_chars=settings.max_chars,
            max_context_chars=settings.max_context_chars,
        )
        if window is None or len(window.text.strip()) < settings.min_chars:
            return False

        self._typing_request_active = True

        def worker() -> None:
            try:
                replacement, metrics = self._slm_polisher.correct_typed_text(
                    source_text=window.text,
                    context_before=window.context_before,
                    context_after=window.context_after,
                    max_tokens=settings.max_tokens,
                    max_chars=settings.max_chars,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("实体键盘 AI 纠错失败: %s", exc)
            else:
                GLib.idle_add(
                    self._offer_typing_correction,
                    generation,
                    focus_generation,
                    window,
                    replacement,
                    bool(metrics.applied),
                    str(metrics.reason),
                )
            finally:
                GLib.idle_add(self._finish_typing_request)

        threading.Thread(
            target=worker,
            name="vocotype-typing-correction",
            daemon=True,
        ).start()
        return False

    def _finish_typing_request(self) -> bool:
        self._typing_request_active = False
        return False

    def _offer_typing_correction(
        self,
        generation: int,
        focus_generation: int,
        window,
        replacement: str,
        applied: bool,
        reason: str,
    ) -> bool:
        if (
            not applied
            or generation != self._typing_generation
            or focus_generation != self._focus_generation
            or not self._is_engine_active()
        ):
            return False

        snapshot, _ = self._capture_surrounding_snapshot()
        if (
            snapshot is None
            or snapshot.text != window.full_text
            or snapshot.cursor_pos != window.cursor
            or snapshot.anchor_pos != window.cursor
            or snapshot.text[window.start : window.end] != window.text
        ):
            logger.debug("忽略过期实体键盘纠错结果: reason=text_changed")
            return False

        suggestion = PendingTypingSuggestion(
            generation=generation,
            focus_generation=focus_generation,
            full_text=window.full_text,
            cursor=window.cursor,
            start=window.start,
            end=window.end,
            original=window.text,
            replacement=str(replacement),
        )
        self._typing_pending = suggestion
        preview = suggestion.replacement.replace("\n", " ")
        if len(preview) > 72:
            preview = f"{preview[:69]}…"
        self._update_auxiliary_status(f"✨ {preview}  · Tab 接受 / Esc 忽略")
        logger.info(
            "实体键盘纠错建议已就绪: source_len=%d replacement_len=%d reason=%s",
            len(suggestion.original),
            len(suggestion.replacement),
            reason,
        )
        return False

    def _dismiss_typing_suggestion(self) -> bool:
        self._cancel_typing_assistant(clear_ui=True)
        return True

    def _apply_typing_suggestion(
        self,
        suggestion: Optional[PendingTypingSuggestion] = None,
    ) -> bool:
        pending = suggestion or self._typing_pending
        if pending is None:
            return False
        if (
            pending.generation != self._typing_generation
            or pending.focus_generation != self._focus_generation
            or not self._is_engine_active()
            or getattr(self, "_replace_capability_state", "unknown") == "unsupported"
        ):
            self._cancel_typing_assistant(clear_ui=True)
            return False

        snapshot, _ = self._capture_surrounding_snapshot()
        if (
            snapshot is None
            or snapshot.text != pending.full_text
            or snapshot.cursor_pos != pending.cursor
            or snapshot.anchor_pos != pending.cursor
            or snapshot.text[pending.start : pending.end] != pending.original
        ):
            self._cancel_typing_assistant(clear_ui=True)
            return False

        self._typing_pending = None
        self._clear_auxiliary_text()
        offset = int(pending.start - pending.cursor)
        length = int(pending.end - pending.start)
        delete_requested = False
        try:
            self.delete_surrounding_text(offset, length)
            delete_requested = True
            # IBus preserves message order for one input context.  Sending the
            # replacement immediately after the delete keeps this operation in
            # one main-loop callback, so focus changes or a fast next key can
            # never leave the user's sentence deleted but unreplaced.
            self.commit_text(IBus.Text.new_from_string(pending.replacement))
        except Exception as exc:
            logger.warning("实体键盘纠错替换失败: %s", exc)
            if delete_requested:
                try:
                    self.commit_text(IBus.Text.new_from_string(pending.original))
                except Exception:
                    logger.error("实体键盘纠错恢复原文失败", exc_info=True)
            self._cancel_typing_assistant(clear_ui=True)
            return False
        expected = pending.full_text[: pending.start] + pending.full_text[pending.end :]
        self._push_undo_state(pending.full_text)
        self._last_internal_edit_text = (
            expected[: pending.start]
            + pending.replacement
            + expected[pending.start :]
        )
        self._last_text_change_source = "typing_correction"
        self._typing_generation += 1
        self._reset_rime_context()
        self._update_auxiliary_status("✓ 已修正 · Ctrl+Z 可撤销")
        GLib.timeout_add(1200, self._clear_auxiliary_text)
        logger.info(
            "实体键盘纠错已应用: source_len=%d replacement_len=%d",
            len(pending.original),
            len(pending.replacement),
        )
        return True

    def _reset_rime_context(self) -> None:
        self._rime_previous_code = ""
        self._rime_previous_commit = ""
        self._rime_previous_commit_at = 0.0
        self._rime_shadow_code = ""
        self._rime_display_order = ()
        self._rime_display_cursor = 0
        self._rime_select_keys = "1234567890"
        shadow = self._rime_context_session
        if shadow is not None:
            try:
                shadow.clear_composition()
            except Exception:
                pass

    def _maybe_reset_rime_context_for_key(self, keyval: int, state: int) -> None:
        if not self._rime_previous_commit:
            return
        if ord("a") <= keyval <= ord("z") or ord("A") <= keyval <= ord("Z"):
            return
        if keyval == ord("'"):
            return
        if self._rime_display_order:
            selection_keyvals = {ord(char) for char in self._rime_select_keys}
            if keyval in selection_keyvals or keyval in {
                int(IBus.KEY_space),
                int(IBus.KEY_Up),
                int(IBus.KEY_Down),
                int(IBus.KEY_Page_Up),
                int(IBus.KEY_Page_Down),
            }:
                return
        self._reset_rime_context()

    def _rime_context_is_adjacent(self) -> bool:
        if not self._supports_surrounding_text():
            return True
        try:
            text_obj, cursor, anchor = self.get_surrounding_text()
            text = text_obj.get_text() if text_obj else ""
            safe_cursor = max(0, min(int(cursor), len(text)))
            return bool(
                int(anchor) == int(cursor)
                and text[:safe_cursor].endswith(self._rime_previous_commit)
            )
        except Exception:
            # Some clients advertise surrounding text but answer too late.
            # TTL + key-boundary resets still prevent long-lived stale state.
            return True

    def _destroy_rime_context_session(self) -> None:
        shadow = self._rime_context_session
        self._rime_context_session = None
        self._reset_rime_context()
        if shadow is None:
            return
        session_id = getattr(shadow, "id", None)
        try:
            shadow.clear_composition()
        except Exception:
            pass
        if session_id is not None:
            with self._session_lock:
                self._active_sessions.discard(session_id)

    def _ensure_rime_context_session(self):
        if not self._rime_contextual_enabled or self._rime_session is None:
            return None
        if self._rime_context_session is not None:
            return self._rime_context_session
        api = None
        session_id = None
        try:
            from pyrime.session import Session

            api = self._rime_session.api
            session_id = api.create_session()
            if not session_id:
                return None
            shadow = Session(
                traits=self._rime_session.traits,
                api=api,
                id=session_id,
            )
            shadow.select_schema(self._rime_profile.schema)
            self._rime_context_session = shadow
            with self._session_lock:
                self._active_sessions.add(session_id)
            return shadow
        except Exception as exc:
            logger.debug("创建 Rime 上下文候选会话失败: %s", exc)
            if api is not None and session_id:
                try:
                    api.destroy_session(session_id)
                except Exception:
                    pass
            return None

    def _remember_rime_commit(self, raw_code: str, committed_text: str) -> None:
        code = normalize_rime_preedit(raw_code)
        text = str(committed_text or "")
        max_chars = self._rime_context_max_previous_chars
        if (
            not self._rime_contextual_enabled
            or not code
            or len(code) > self._rime_context_max_code_chars
            or not 1 <= len(text) <= max_chars
            or re.fullmatch(r"[\u3400-\u9fff]+", text) is None
        ):
            self._reset_rime_context()
            return
        self._rime_previous_code = code
        self._rime_previous_commit = text
        self._rime_previous_commit_at = time.monotonic()
        self._rime_shadow_code = ""
        self._rime_display_order = ()
        self._rime_display_cursor = 0
        shadow = self._rime_context_session
        if shadow is not None:
            try:
                shadow.clear_composition()
            except Exception:
                pass

    def _contextual_rime_order(self, context) -> tuple[int, ...]:
        menu = getattr(context, "menu", None)
        candidates = list(getattr(menu, "candidates", []) or [])
        identity = tuple(range(len(candidates)))
        self._rime_display_order = identity
        if (
            not self._rime_contextual_enabled
            or not self._rime_previous_code
            or not self._rime_previous_commit
            or len(candidates) < 2
        ):
            return identity
        if (
            time.monotonic() - self._rime_previous_commit_at
            > self._rime_context_ttl_seconds
            or not self._rime_context_is_adjacent()
        ):
            self._reset_rime_context()
            return identity

        composition = getattr(context, "composition", None)
        current_code = normalize_rime_preedit(
            getattr(composition, "preedit", "") if composition else ""
        )
        combined_code = f"{self._rime_previous_code}{current_code}"
        if (
            not current_code
            or len(combined_code) > self._rime_context_max_code_chars
        ):
            return identity

        shadow = self._ensure_rime_context_session()
        if shadow is None:
            return identity
        try:
            if not combined_code.startswith(self._rime_shadow_code):
                shadow.clear_composition()
                self._rime_shadow_code = ""
            for char in combined_code[len(self._rime_shadow_code) :]:
                shadow.process_key(ord(char), 0)
            self._rime_shadow_code = combined_code
            shadow_context = shadow.get_context()
            shadow_menu = getattr(shadow_context, "menu", None)
            combined_candidates = [
                item.text
                for item in list(getattr(shadow_menu, "candidates", []) or [])[:12]
            ]
            order = contextual_candidate_order(
                self._rime_previous_commit,
                combined_candidates,
                [item.text for item in candidates],
            )
            self._rime_display_order = order
            if order != identity:
                logger.debug(
                    "Rime 上下文候选提升: original_index=%d candidate_count=%d",
                    order[0],
                    len(order),
                )
            return order
        except Exception as exc:
            logger.debug("Rime 上下文候选查询失败: %s", exc)
            self._rime_shadow_code = ""
            try:
                shadow.clear_composition()
            except Exception:
                pass
            return identity

    def _map_rime_selection_key(self, keyval: int) -> int:
        order = self._rime_display_order
        if not order:
            return int(keyval)
        if keyval == IBus.KEY_space:
            display_index = int(self._rime_display_cursor)
        else:
            try:
                display_index = self._rime_select_keys.index(chr(int(keyval)))
            except (ValueError, OverflowError):
                return int(keyval)
        if display_index >= len(order):
            return int(keyval)
        original_index = int(order[display_index])
        if original_index >= len(self._rime_select_keys):
            return int(keyval)
        if keyval == IBus.KEY_space and original_index == 0:
            return int(keyval)
        return ord(self._rime_select_keys[original_index])

    def _move_rime_display_cursor(self, keyval: int) -> bool:
        order = self._rime_display_order
        if len(order) < 2 or order == tuple(range(len(order))):
            return False
        if keyval == IBus.KEY_Down:
            delta = 1
        elif keyval == IBus.KEY_Up:
            delta = -1
        else:
            return False
        self._rime_display_cursor = max(
            0,
            min(len(order) - 1, self._rime_display_cursor + delta),
        )
        context = self._rime_session.get_context() if self._rime_session else None
        if context is not None:
            self._update_rime_ui(context)
        return True

    def _forward_key_to_rime(self, keyval, keycode, state) -> bool:
        """将按键事件转发给 Rime（使用 pyrime）"""
        if not self._rime_enabled:
            logger.info("Rime 未启用，按键不处理")
            return False

        # 懒加载初始化 Rime
        if not self._init_rime_session():
            logger.warning("Rime 初始化失败，按键不处理")
            return False

        try:
            # 将 IBus modifier 转换为 Rime modifier
            # IBus 和 Rime 都使用 X11 keysym 和类似的 modifier mask
            is_release = bool(state & IBus.ModifierType.RELEASE_MASK)

            # Rime 不处理 key release 事件
            if is_release:
                return False

            # 构建 Rime modifier mask
            rime_mask = 0
            if state & IBus.ModifierType.SHIFT_MASK:
                rime_mask |= 1 << 0  # kShiftMask
            if state & IBus.ModifierType.LOCK_MASK:
                rime_mask |= 1 << 1  # kLockMask
            if state & IBus.ModifierType.CONTROL_MASK:
                rime_mask |= 1 << 2  # kControlMask
            if state & IBus.ModifierType.MOD1_MASK:
                rime_mask |= 1 << 3  # kAltMask

            if rime_mask == 0 and self._move_rime_display_cursor(int(keyval)):
                return True

            before_context = self._rime_session.get_context()
            before_composition = getattr(before_context, "composition", None)
            raw_preedit = (
                getattr(before_composition, "preedit", "")
                if before_composition is not None
                else ""
            )
            mapped_keyval = (
                self._map_rime_selection_key(int(keyval))
                if rime_mask == 0
                else int(keyval)
            )

            # 处理按键。显示候选若被上下文重排，空格/数字键会映射回
            # Rime 原始候选索引，确保“看到的第一项”就是实际上屏项。
            handled = self._rime_session.process_key(mapped_keyval, rime_mask)
            logger.debug(
                "Rime process_key: keyval=%s mapped=%s mask=%s handled=%s",
                keyval,
                mapped_keyval,
                rime_mask,
                handled,
            )

            # 检查是否有提交的文本
            commit = self._rime_session.get_commit()
            if commit and commit.text:
                self._clear_preedit()
                self.hide_lookup_table()
                self.commit_text(IBus.Text.new_from_string(commit.text))
                logger.info("Rime 提交文本: len=%d", len(commit.text))
                self._remember_rime_commit(raw_preedit, commit.text)
                self._schedule_typing_correction(commit.text)

            # 更新预编辑和候选词
            context = self._rime_session.get_context()
            if context:
                self._update_rime_ui(context)
            else:
                self._clear_preedit()
                self.hide_lookup_table()

            return handled

        except Exception as exc:
            logger.error("Rime 处理按键失败: %s", exc)
            import traceback
            traceback.print_exc()
            return False

    def _update_rime_ui(self, context):
        """根据 Rime Context 更新 IBus UI"""
        try:
            # 更新预编辑文本
            composition = getattr(context, "composition", None)
            preedit_text = composition.preedit if composition and composition.preedit else ""
            if preedit_text:
                ibus_text = IBus.Text.new_from_string(preedit_text)
                # 添加下划线样式
                ibus_text.append_attribute(
                    IBus.AttrType.UNDERLINE,
                    IBus.AttrUnderline.SINGLE,
                    0,
                    len(preedit_text)
                )
                cursor_pos = composition.cursor_pos if composition else len(preedit_text)
                self.update_preedit_text(ibus_text, cursor_pos, True)
            else:
                self._clear_preedit()

            # 更新候选词列表
            menu = getattr(context, "menu", None)
            if not menu or not getattr(menu, "candidates", None):
                self._rime_display_order = ()
                self._rime_display_cursor = 0
                self.hide_lookup_table()
                return

            logger.debug("Rime menu: candidates=%d, page_size=%d, highlighted=%d",
                        len(menu.candidates),
                        menu.page_size, menu.highlighted_candidate_index)
            if menu.candidates:
                previous_order = self._rime_display_order
                select_keys = str(getattr(menu, "select_keys", "") or "1234567890")
                self._rime_select_keys = select_keys
                order = self._contextual_rime_order(context)
                identity = tuple(range(len(order)))
                if order != previous_order:
                    self._rime_display_cursor = (
                        0 if order != identity else int(menu.highlighted_candidate_index)
                    )
                elif order == identity:
                    self._rime_display_cursor = int(menu.highlighted_candidate_index)
                self._rime_display_cursor = max(
                    0,
                    min(len(order) - 1, int(self._rime_display_cursor)),
                )
                lookup_table = IBus.LookupTable.new(
                    page_size=menu.page_size,
                    cursor_pos=self._rime_display_cursor,
                    cursor_visible=True,
                    round=False
                )

                for display_index, original_index in enumerate(order):
                    candidate = menu.candidates[original_index]
                    text = candidate.text
                    if candidate.comment:
                        text = f"{text} {candidate.comment}"
                    lookup_table.append_candidate(IBus.Text.new_from_string(text))
                    logger.debug(
                        "  候选 display=%d original=%d len=%d",
                        display_index,
                        original_index,
                        len(text),
                    )

                self.update_lookup_table(lookup_table, True)
                logger.debug("update_lookup_table called with %d candidates", len(menu.candidates))
            else:
                self._rime_display_order = ()
                self._rime_display_cursor = 0
                self.hide_lookup_table()

        except Exception as exc:
            self._rime_display_order = ()
            self._rime_display_cursor = 0
            logger.warning("更新 Rime UI 失败: %s", exc)

    def _is_ibus_switch_hotkey(self, keyval, state) -> bool:
        """让输入法切换热键走 IBus 全局处理"""
        # 只拦截 Super+Space (输入法切换)，不拦截 Ctrl+Space (中英切换)
        if keyval == IBus.KEY_space and state & (IBus.ModifierType.SUPER_MASK | IBus.ModifierType.MOD4_MASK):
            return True
        if keyval in (IBus.KEY_Shift_L, IBus.KEY_Shift_R) and state & IBus.ModifierType.MOD1_MASK:
            return True
        if keyval in (IBus.KEY_Shift_L, IBus.KEY_Shift_R) and state & IBus.ModifierType.CONTROL_MASK:
            return True
        return False

    def _stop_audio_capture(self, timeout: float = 1.0) -> bool:
        """Stop one capture generation without allowing it to leak into the next."""
        self._stop_event.set()
        capture_stop_event = self._capture_stop_event
        if capture_stop_event is not None:
            capture_stop_event.set()
        audio_queue = getattr(self, "_audio_queue", None)
        if audio_queue is not None:
            try:
                # Wake a capture thread blocked in Queue.get immediately.  The
                # old 100ms polling timeout was visible as avoidable lag after
                # pressing Alt+1/2/3 to stop.
                audio_queue.put_nowait(_CAPTURE_WAKEUP)
            except queue.Full:
                # A full queue already guarantees Queue.get can return.
                pass

        if self._stream:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                logger.debug("关闭音频流失败", exc_info=True)
            self._stream = None

        thread = self._capture_thread
        if thread is None:
            self._capture_stop_event = None
            self._endpoint_detector = None
            return True
        if thread is threading.current_thread():
            logger.warning("录音线程尝试等待自身，保留线程引用避免新会话串音")
            return False
        thread.join(timeout=max(0.1, float(timeout)))
        if thread.is_alive():
            logger.error("录音采集线程未能在 %.1f 秒内退出，阻止下一次录音", timeout)
            return False
        self._capture_thread = None
        self._capture_stop_event = None
        self._endpoint_detector = None
        return True

    def _auto_stop_voice_session(self, session_id: int, reason: str) -> bool:
        """Stop one current toggle session after local endpoint detection."""
        if int(session_id) != self._voice_session_id or not self._is_recording:
            return False
        if not self._recording_by_toggle:
            return False
        logger.info("检测到语音结束，自动停止录音: reason=%s", reason)
        self._stop_and_transcribe()
        return False

    def _release_slm_for_session(self, session_id: int) -> None:
        """Release SLM only if the worker still belongs to this session."""
        if int(session_id) != self._voice_session_id:
            logger.debug(
                "跳过旧会话 SLM release: session=%s current=%s",
                session_id,
                self._voice_session_id,
            )
            return
        self._slm_polisher.release()

    def _start_recording(
        self,
        long_mode: bool = False,
        edit_mode: bool = False,
        auto_submit: bool = False,
        assistant_mode: str = "",
    ):
        """开始录音"""
        if self._is_recording:
            return
        if self._capture_thread is not None and self._capture_thread.is_alive():
            self._show_runtime_error("上一段录音仍在收尾，请稍后再试")
            return

        try:
            import sounddevice as sd

            self._is_recording = True
            self._recording_long_mode = long_mode
            self._recording_edit_mode = edit_mode
            self._recording_auto_submit = auto_submit
            self._recording_assistant_mode = str(assistant_mode or "").strip().lower()
            self._recording_workflow = (
                self._workflow_manager.resolve(self._get_active_window_context())
                if long_mode and self._workflow_manager.enabled
                else WorkflowDecision()
            )
            self._recording_focus_generation = self._focus_generation
            if self._recording_assistant_mode:
                session_mode = self._recording_assistant_mode
            elif edit_mode:
                session_mode = "edit"
            elif long_mode:
                session_mode = "long"
            elif auto_submit:
                session_mode = "submit"
            else:
                session_mode = "normal"
            session = self._voice_session_controller.start(
                session_mode,
                self._recording_focus_generation,
            )
            self._voice_session_id = session.session_id
            self._audio_frames.clear()
            self._stop_event.clear()
            capture_stop_event = threading.Event()
            self._capture_stop_event = capture_stop_event
            self._audio_callback_status_count = 0
            self._audio_input_overflow_count = 0
            self._audio_queue_dropped_blocks = 0

            # 清空队列
            while not self._audio_queue.empty():
                try:
                    self._audio_queue.get_nowait()
                except queue.Empty:
                    break

            device = self._resolve_input_device(sd)
            device_decision = self._input_device_decision
            if not device_decision.available:
                raise RuntimeError(device_decision.message)

            def audio_callback(indata, frame_count, time_info, status):
                if capture_stop_event.is_set():
                    return
                if status:
                    self._audio_callback_status_count += 1
                    if bool(getattr(status, "input_overflow", False)):
                        self._audio_input_overflow_count += 1
                try:
                    self._audio_queue.put_nowait(indata.copy())
                except queue.Full:
                    self._audio_queue_dropped_blocks += 1

            # 真正打开流时仍可能因蓝牙断开、权限或 PortAudio
            # 瞬时状态而失败；这里才是最终的运行时回退边界。
            (
                self._stream,
                sample_rate,
                _device_name,
                device_decision,
            ) = self._open_input_stream_with_fallback(
                sd,
                device_decision,
                audio_callback,
            )
            self._input_device_decision = device_decision
            self._native_sample_rate = sample_rate
            self._endpoint_detector = (
                VoiceEndpointDetector(sample_rate, self._endpoint_settings)
                if self._recording_by_toggle and self._endpoint_settings.enabled
                else None
            )

            # 启动采集线程
            def capture_loop():
                while not capture_stop_event.is_set():
                    try:
                        frame = self._audio_queue.get(timeout=0.1)
                        if frame is _CAPTURE_WAKEUP or capture_stop_event.is_set():
                            break
                        self._audio_frames.append(frame)
                        detector = self._endpoint_detector
                        if detector is not None:
                            decision = detector.feed(frame)
                            if decision.should_stop:
                                GLib.idle_add(
                                    self._auto_stop_voice_session,
                                    session.session_id,
                                    decision.reason,
                                )
                                # Schedule at most once.  The main loop owns
                                # stopping/closing the PortAudio stream.
                                self._endpoint_detector = None
                    except queue.Empty:
                        continue

            self._capture_thread = threading.Thread(target=capture_loop, daemon=True)
            self._capture_thread.start()

            def recording_detail(text: str) -> str:
                if not device_decision.fallback_used:
                    return text
                return f"{text}\n⚠ {device_decision.message}"

            # 显示录音状态
            if self._recording_assistant_mode == "ask":
                selected_len = len(
                    self._assistant_snapshot.selected_text
                    if self._assistant_snapshot is not None
                    else ""
                )
                self._show_voice_status(
                    "✨ 正在录音 · Ask AI",
                    (
                        recording_detail(f"再按 Alt+4 停止 · 处理已选中的 {selected_len} 个字符")
                        if selected_len
                        else recording_detail("再按 Alt+4 停止 · 直接向 AI 提问")
                    ),
                    "✨ Ask AI 录音中",
                )
                self._slm_polisher.prewarm(long_mode=True)
            elif self._recording_assistant_mode == "translate":
                selected_len = len(
                    self._assistant_snapshot.selected_text
                    if self._assistant_snapshot is not None
                    else ""
                )
                self._show_voice_status(
                    "🌐 正在录音 · 语音翻译",
                    (
                        recording_detail(
                            f"再按 Alt+5 停止 · 将选中 {selected_len} 字翻译为 "
                            f"{self._assistant_translation_target}"
                        )
                        if selected_len
                        else recording_detail(
                            f"再按 Alt+5 停止 · 翻译为 {self._assistant_translation_target}"
                        )
                    ),
                    "🌐 翻译录音中",
                )
                self._slm_polisher.prewarm(long_mode=True)
            elif edit_mode:
                edit_status = self._build_edit_env_status(self._edit_snapshot)
                self._show_voice_status(
                    "🎙️ 正在录音 · 语音编辑",
                    recording_detail("松开 Ctrl+F9 后执行编辑指令"),
                    edit_status,
                )
                # 编辑模式也可能调用本地 SLM，录音期间预热减少松键后等待。
                self._slm_polisher.prewarm(long_mode=True)
            elif long_mode:
                self._show_voice_status(
                    "🎙️ 正在录音 · 长句润色",
                    recording_detail(
                        "说完自动停止，也可再按 Alt+2 结束并润色"
                        if self._endpoint_detector is not None
                        else "再按 Alt+2 停止，识别后自动润色"
                    ),
                    "🎤 录音中（长句）",
                )
                # 录音期间并行预加载本地一次性 SLM，减少松键后的等待时间
                self._slm_polisher.prewarm(long_mode=True)
            elif auto_submit:
                self._show_voice_status(
                    "🎙️ 正在录音 · 自动发送",
                    recording_detail(
                        "说完自动停止，也可再按 Alt+3 结束并发送"
                        if self._endpoint_detector is not None
                        else "再按 Alt+3 停止，识别后自动回车"
                    ),
                    "🎤 录音中（自动发送）",
                )
            else:
                self._show_voice_status(
                    "🎙️ 正在录音",
                    recording_detail(
                        "说完自动停止，也可再按 Alt+1 结束"
                        if self._endpoint_detector is not None
                        else "再按 Alt+1 停止并输入文字"
                    ),
                    "🎤 录音中",
                )
            mode_name = session.mode
            logger.info("开始录音 mode=%s", mode_name)
            if self._recording_workflow.name != "default":
                logger.info(
                    "录音工作流: name=%s profile=%s glossary_count=%d",
                    self._recording_workflow.name,
                    self._recording_workflow.prompt_profile or "default",
                    len(self._recording_workflow.glossary),
                )

            # 确保ASR已初始化
            self._ensure_asr_ready()

        except Exception as e:
            logger.error(f"启动录音失败: {e}")
            if self._capture_thread is None:
                self._capture_stop_event = None
            self._endpoint_detector = None
            self._is_recording = False
            self._recording_long_mode = False
            self._recording_edit_mode = False
            self._recording_auto_submit = False
            self._recording_assistant_mode = ""
            self._recording_by_toggle = False
            self._recording_workflow = WorkflowDecision()
            self._assistant_snapshot = None
            self._show_error(f"录音失败: {e}")

    def _log_audio_capture_health(self) -> None:
        if self._audio_callback_status_count or self._audio_queue_dropped_blocks:
            logger.warning(
                "录音期间音频缓冲异常: callback_status=%d input_overflow=%d queue_dropped=%d",
                self._audio_callback_status_count,
                self._audio_input_overflow_count,
                self._audio_queue_dropped_blocks,
            )

    def _record_latency_sample(
        self,
        mode: str,
        *,
        capture_ms: float,
        prepare_ms: float,
        asr_wait_ms: float,
        asr_ms: float,
        slm_ms: float,
        delivery_ms: float,
        total_ms: float,
        outcome: str,
    ) -> None:
        """Record numeric pipeline timings without touching the hot key path."""
        metrics = getattr(self, "_latency_metrics", None)
        if metrics is None:
            return
        try:
            metrics.record(
                mode,
                capture_ms=capture_ms,
                prepare_ms=prepare_ms,
                asr_wait_ms=asr_wait_ms,
                asr_ms=asr_ms,
                slm_ms=slm_ms,
                delivery_ms=delivery_ms,
                total_ms=total_ms,
                outcome=outcome,
            )
        except Exception:
            logger.debug("记录语音延迟指标失败", exc_info=True)

    def _stop_recording(self):
        """停止录音（不转录）"""
        if not self._is_recording:
            return

        long_mode = self._recording_long_mode
        edit_mode = self._recording_edit_mode
        assistant_mode = self._recording_assistant_mode
        recording_session_id = self._voice_session_id
        capture_stopped = self._stop_audio_capture()

        self._log_audio_capture_health()

        self._is_recording = False
        self._recording_long_mode = False
        self._recording_edit_mode = False
        self._recording_auto_submit = False
        self._recording_assistant_mode = ""
        self._recording_by_toggle = False
        self._recording_workflow = WorkflowDecision()
        self._close_voice_status()
        if long_mode or edit_mode or assistant_mode:
            self._release_slm_for_session(recording_session_id)
        if edit_mode:
            self._edit_snapshot = None
        if assistant_mode:
            self._assistant_snapshot = None
        if not capture_stopped:
            self._audio_frames.clear()
            self._show_runtime_error("录音线程未能及时停止，请稍后重试")
            return
        logger.info("录音已停止")

    def _stop_and_transcribe(self):
        """停止录音并转录"""
        if not self._is_recording:
            return

        long_mode = self._recording_long_mode
        edit_mode = self._recording_edit_mode
        auto_submit = self._recording_auto_submit
        assistant_mode = self._recording_assistant_mode
        recording_workflow = self._recording_workflow
        recording_focus_generation = self._recording_focus_generation
        recording_session_id = self._voice_session_id
        edit_snapshot = self._edit_snapshot if edit_mode else None
        assistant_snapshot = (
            self._assistant_snapshot
            if assistant_mode in {"ask", "translate"}
            else None
        )
        if assistant_mode:
            mode_name = assistant_mode
        elif edit_mode:
            mode_name = "edit"
        elif long_mode:
            mode_name = "long"
        elif auto_submit:
            mode_name = "submit"
        else:
            mode_name = "normal"

        # 停止录音
        def idle(callback, *args):
            return GLib.idle_add(
                self._run_voice_session_callback,
                recording_session_id,
                callback,
                *args,
            )

        capture_stop_started = time.perf_counter()
        capture_stopped = self._stop_audio_capture()
        capture_ms = (time.perf_counter() - capture_stop_started) * 1000.0

        def record_early(outcome: str) -> None:
            self._record_latency_sample(
                mode_name,
                capture_ms=capture_ms,
                prepare_ms=0.0,
                asr_wait_ms=0.0,
                asr_ms=0.0,
                slm_ms=0.0,
                delivery_ms=0.0,
                total_ms=(time.perf_counter() - capture_stop_started) * 1000.0,
                outcome=outcome,
            )

        self._log_audio_capture_health()

        self._is_recording = False
        self._recording_long_mode = False
        self._recording_edit_mode = False
        self._recording_auto_submit = False
        self._recording_assistant_mode = ""
        self._recording_by_toggle = False
        self._recording_workflow = WorkflowDecision()
        self._edit_snapshot = None
        self._assistant_snapshot = None

        if not capture_stopped:
            self._audio_frames.clear()
            self._voice_session_controller.transition(recording_session_id, "error")
            self._show_runtime_error("录音线程未能及时停止，请稍后重试")
            if long_mode or edit_mode or assistant_mode:
                self._release_slm_for_session(recording_session_id)
            record_early("capture_stop_failed")
            return

        if (edit_mode or assistant_mode) and not self._is_engine_active():
            self._show_nonintrusive_error("当前输入法已非活动状态，已取消 AI 操作")
            if long_mode or edit_mode or assistant_mode:
                self._release_slm_for_session(recording_session_id)
            record_early("focus_changed")
            return

        # 检查是否有音频数据
        if not self._audio_frames:
            if long_mode or edit_mode or assistant_mode:
                self._release_slm_for_session(recording_session_id)
            self._show_nonintrusive_error("没有录到声音，请重试", 2200)
            record_early("no_audio")
            return

        # 合并音频
        audio_data = np.concatenate(self._audio_frames).flatten()
        self._audio_frames.clear()

        has_signal, audio_rms, audio_peak = self._audio_has_signal(audio_data)
        logger.info(
            "录音电平: rms=%.2f peak=%d native_sample_rate=%d",
            audio_rms,
            audio_peak,
            self._native_sample_rate,
        )
        if not has_signal:
            if long_mode or edit_mode or assistant_mode:
                self._release_slm_for_session(recording_session_id)
            idle(
                self._show_nonintrusive_error,
                "没有检测到有效麦克风声音，请检查系统输入设备和音量",
                3500,
            )
            record_early("no_signal")
            return

        duration = len(audio_data) / self._native_sample_rate
        logger.info("录音完成，时长: %.2f秒, mode=%s", duration, mode_name)

        # 检查是否太短
        if duration < 0.3:
            if long_mode or edit_mode or assistant_mode:
                self._release_slm_for_session(recording_session_id)
            self._show_nonintrusive_error("录音时间太短，请再说一次", 2200)
            record_early("too_short")
            return

        # 显示识别中状态
        if assistant_mode == "ask":
            self._show_voice_status(
                "⏳ 正在识别 Ask AI 指令",
                "随后将处理选中的文字",
                "⏳ Ask AI 识别中",
            )
        elif assistant_mode == "translate":
            self._show_voice_status(
                "⏳ 正在识别待翻译语音",
                f"随后翻译为 {self._assistant_translation_target}",
                "⏳ 翻译识别中",
            )
        elif edit_mode:
            self._show_voice_status(
                "⏳ 正在识别编辑指令",
                "识别完成后执行语音编辑",
                "⏳ 识别编辑指令中",
            )
        elif long_mode:
            self._show_voice_status(
                "⏳ 正在识别长句",
                "随后将自动润色",
                "⏳ 识别+润色中",
            )
        elif auto_submit:
            self._show_voice_status(
                "⏳ 正在识别 · 自动发送",
                "文字上屏后将自动回车",
                "⏳ 识别中（自动发送）",
            )
        else:
            self._show_voice_status(
                "⏳ 正在识别语音",
                "识别完成后自动输入文字",
                "⏳ 识别中",
            )

        # 在后台线程中转录
        def do_transcribe():
            prepare_ms = 0.0
            asr_wait_ms = 0.0
            asr_ms = 0.0
            slm_ms = 0.0
            delivery_ms = 0.0
            outcome = "error"
            try:
                # 重采样
                prepare_started = time.perf_counter()
                audio_16k = resample_audio(audio_data, self._native_sample_rate, SAMPLE_RATE)

                # 写入临时文件
                with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as f:
                    temp_path = f.name
                    from app.wave_writer import write_wav
                    write_wav(Path(temp_path), audio_16k.tobytes(), SAMPLE_RATE)
                prepare_ms = (time.perf_counter() - prepare_started) * 1000.0

                try:
                    # 等待共享ASR就绪
                    cls = type(self)
                    asr_wait_started = time.perf_counter()
                    asr_ready = cls._shared_asr_ready.wait(timeout=30)
                    asr_wait_ms = (time.perf_counter() - asr_wait_started) * 1000.0
                    if not asr_ready:
                        with cls._shared_asr_lock:
                            err = cls._shared_asr_init_error or "ASR未就绪"
                        outcome = "asr_not_ready"
                        idle(self._show_error, err)
                        return

                    with cls._shared_asr_lock:
                        asr_server = cls._shared_asr_server
                    if asr_server is None:
                        outcome = "asr_unavailable"
                        idle(self._show_error, "ASR实例不可用")
                        return

                    # 转录
                    asr_start = time.perf_counter()
                    result = asr_server.transcribe_audio(
                        temp_path,
                        options=self._runtime_config.get("asr"),
                    )
                    asr_ms = (time.perf_counter() - asr_start) * 1000.0

                    if result.get("success"):
                        text = result.get("text", "").strip()
                        correction_result = self._correction_manager.apply(text)
                        if correction_result.changed:
                            text = correction_result.text
                            logger.info(
                                "已应用个人纠错表: replacements=%d",
                                correction_result.replacement_count,
                            )
                        command_result = self._voice_command_processor.process(
                            text,
                            mode=mode_name,
                        )
                        if command_result.changed:
                            text = command_result.text
                            logger.info(
                                "已应用确定性语音格式命令: mode=%s count=%d",
                                mode_name,
                                command_result.command_count,
                            )
                        if text:
                            final_text = text
                            slm_ms = 0.0
                            slm_reason = "not_used"
                            slm_used = False

                            if assistant_mode:
                                # A newer recording supersedes this worker.  Do
                                # not spend another remote request on a result
                                # that the main loop will discard anyway.
                                if not self._is_voice_session_current(
                                    recording_session_id
                                ):
                                    outcome = "stale_session"
                                    return
                                if assistant_mode == "ask":
                                    (
                                        source_text,
                                        instruction,
                                        replace_selection,
                                    ) = self._prepare_ask_request(
                                        text,
                                        assistant_snapshot,
                                    )
                                    if replace_selection:
                                        progress_summary = "✨ Ask AI 正在处理选中文字"
                                        progress_body = "完成前请不要切换输入框或修改原文"
                                    else:
                                        progress_summary = "✨ Ask AI 正在回答"
                                        progress_body = "答案将直接输入到当前光标位置"
                                else:
                                    replace_selection = False
                                    selected_translation = bool(
                                        assistant_snapshot is not None
                                        and assistant_snapshot.selected_text
                                    )
                                    if selected_translation:
                                        source_text = assistant_snapshot.selected_text
                                        instruction = ""
                                        target_language = (
                                            self._parse_translation_target(text)
                                            or self._assistant_translation_target
                                        )
                                        progress_summary = "🌐 正在翻译选中文字"
                                        progress_body = f"目标语言：{target_language}"
                                    else:
                                        source_text = text
                                        instruction = ""
                                        target_language = self._assistant_translation_target
                                        progress_summary = "🌐 正在翻译语音"
                                        progress_body = (
                                            f"目标语言：{target_language}"
                                        )

                                if len(source_text) > self._assistant_max_source_chars:
                                    outcome = "input_too_long"
                                    idle(
                                        self._show_nonintrusive_error,
                                        f"待处理文字过长，请控制在 {self._assistant_max_source_chars} 字以内",
                                        3000,
                                    )
                                    return

                                idle(
                                    self._show_voice_status,
                                    progress_summary,
                                    progress_body,
                                    "✨ AI 处理中",
                                )
                                transformed_text, metrics = (
                                    self._slm_polisher.transform_with_instruction(
                                        source_text=source_text,
                                        instruction=instruction,
                                        task=assistant_mode,
                                        target_language=(
                                            target_language
                                            if assistant_mode == "translate"
                                            else self._assistant_translation_target
                                        ),
                                        max_output_chars=self._assistant_max_output_chars,
                                    )
                                )
                                if not self._is_voice_session_current(
                                    recording_session_id
                                ):
                                    outcome = "stale_session"
                                    return
                                slm_ms = metrics.latency_ms
                                slm_reason = metrics.reason
                                slm_used = metrics.used
                                logger.info(
                                    "转录流水线 mode=%s asr_ms=%.2f slm_used=%s slm_ms=%.2f fallback_reason=%s",
                                    assistant_mode,
                                    asr_ms,
                                    slm_used,
                                    slm_ms,
                                    slm_reason,
                                )
                                if self._slm_polisher.is_failure_reason(metrics.reason):
                                    outcome = "slm_failed"
                                    idle(
                                        self._show_nonintrusive_error,
                                        self._slm_polisher.format_failure_message(
                                            metrics.reason
                                        ),
                                    )
                                    return
                                if metrics.reason == "invalid_output":
                                    outcome = "slm_invalid_output"
                                    idle(
                                        self._show_nonintrusive_error,
                                        "AI 结果未通过安全校验，未修改原文",
                                        3000,
                                    )
                                    return

                                should_replace_selection = bool(
                                    assistant_snapshot is not None
                                    and assistant_snapshot.selected_text
                                    and (
                                        assistant_mode == "translate"
                                        or replace_selection
                                    )
                                )
                                if should_replace_selection:
                                    idle(
                                        self._replace_assistant_result,
                                        transformed_text,
                                        assistant_snapshot,
                                        recording_focus_generation,
                                        "Ask AI 完成"
                                        if assistant_mode == "ask"
                                        else "翻译选区完成",
                                    )
                                else:
                                    idle(
                                        self._commit_assistant_result,
                                        transformed_text,
                                        recording_focus_generation,
                                        "Ask AI 回答完成"
                                        if assistant_mode == "ask"
                                        else "翻译完成",
                                        assistant_mode,
                                    )
                                outcome = "submitted"
                                return

                            if edit_mode:
                                if edit_snapshot is None:
                                    logger.warning("编辑模式缺少上下文快照")
                                    idle(self._show_nonintrusive_error, "编辑上下文获取失败，请重试")
                                    return

                                rewritten_instruction = self._rewrite_insert_generation_instruction(text)
                                direct_result = self._apply_direct_edit_command(edit_snapshot, text)
                                if direct_result.handled:
                                    outcome = "submitted"
                                    if direct_result.mode == "key_events":
                                        idle(
                                            self._run_key_events,
                                            direct_result.key_events,
                                            direct_result.hint,
                                        )
                                    elif direct_result.mode == "commit_only":
                                        if direct_result.record_history:
                                            self._push_undo_state(edit_snapshot.text)
                                        if direct_result.new_text:
                                            self._last_internal_edit_text = self._predict_commit_result(
                                                edit_snapshot,
                                                direct_result.new_text,
                                            )
                                            idle(
                                                self._commit_text,
                                                direct_result.new_text,
                                                "voice_edit",
                                            )
                                        if direct_result.hint:
                                            idle(self._show_hint, direct_result.hint, 1200)
                                    elif direct_result.mode == "no_replace":
                                        idle(self._show_hint, direct_result.hint, 1200)
                                    else:
                                        target_text = (
                                            edit_snapshot.text
                                            if direct_result.new_text is None
                                            else direct_result.new_text
                                        )
                                        idle(
                                            self._replace_surrounding_text,
                                            target_text,
                                            edit_snapshot.text,
                                            edit_snapshot.cursor_pos,
                                            direct_result.record_history,
                                            direct_result.hint,
                                        )
                                    logger.info(
                                        "编辑模式命中确定性命令: instruction=%s mode=%s hint=%s",
                                        text,
                                        direct_result.mode,
                                        direct_result.hint,
                                    )
                                    return

                                idle(
                                    self._show_voice_status,
                                    "✍️ 正在执行语音编辑",
                                    "正在根据输入框上下文修改文字",
                                    "✍️ 正在编辑",
                                )
                                slm_instruction = rewritten_instruction or text
                                if rewritten_instruction:
                                    logger.info(
                                        "编辑模式命中输入生成指令: instruction=%s rewritten=%s",
                                        text,
                                        slm_instruction,
                                    )
                                edited_text, metrics = self._slm_polisher.edit_with_instruction(
                                    context_text=edit_snapshot.text,
                                    instruction=slm_instruction,
                                    cursor_pos=edit_snapshot.cursor_pos,
                                    anchor_pos=edit_snapshot.anchor_pos,
                                    selected_text=edit_snapshot.selected_text,
                                )
                                slm_ms = metrics.latency_ms
                                slm_reason = metrics.reason
                                slm_used = metrics.used

                                if self._slm_polisher.is_failure_reason(metrics.reason):
                                    logger.warning(
                                        "编辑模式 SLM 调用失败: reason=%s",
                                        metrics.reason,
                                    )
                                    outcome = "slm_failed"
                                    idle(
                                        self._show_nonintrusive_error,
                                        self._slm_polisher.format_failure_message(metrics.reason),
                                    )
                                    return

                                logger.info(
                                    "转录流水线 mode=%s asr_ms=%.2f slm_used=%s slm_ms=%.2f fallback_reason=%s",
                                    "edit",
                                    asr_ms,
                                    slm_used,
                                    slm_ms,
                                    slm_reason,
                                )
                                idle(
                                    self._replace_surrounding_text,
                                    edited_text,
                                    edit_snapshot.text,
                                    edit_snapshot.cursor_pos,
                                    True,
                                    "",
                                )
                                outcome = "submitted"
                                return

                            if long_mode:
                                should_polish = self._slm_polisher.should_polish(
                                    text,
                                    long_mode=True,
                                )
                                if should_polish:
                                    idle(
                                        self._show_voice_status,
                                        "✨ 正在润色长句",
                                        "保持原意并整理口语与标点",
                                        "✨ 润色中",
                                    )
                                    polished_text, metrics = self._slm_polisher.polish(
                                        text,
                                        long_mode=True,
                                        prompt_profile=recording_workflow.prompt_profile,
                                        glossary=recording_workflow.glossary or None,
                                    )
                                    slm_ms = metrics.latency_ms
                                    slm_reason = metrics.reason
                                    slm_used = metrics.used
                                    if self._slm_polisher.is_failure_reason(metrics.reason):
                                        logger.warning(
                                            "长句 SLM 调用失败: reason=%s",
                                            metrics.reason,
                                        )
                                        outcome = "slm_failed"
                                        logger.info(
                                            "转录流水线 mode=%s asr_ms=%.2f slm_used=%s slm_ms=%.2f fallback_reason=%s",
                                            "long",
                                            asr_ms,
                                            slm_used,
                                            slm_ms,
                                            slm_reason,
                                        )
                                        if self._slm_fallback_to_original:
                                            final_text = polished_text
                                            idle(
                                                self._show_nonintrusive_error,
                                                self._slm_polisher.format_failure_message(
                                                    metrics.reason
                                                ) + "，已使用原始识别文本",
                                                3000,
                                            )
                                        else:
                                            idle(
                                                self._show_error,
                                                self._slm_polisher.format_failure_message(
                                                    metrics.reason
                                                ),
                                            )
                                            return
                                    final_text = polished_text
                                else:
                                    slm_reason = (
                                        "disabled"
                                        if not self._slm_polisher.enabled
                                        else "too_short"
                                    )

                            logger.info(
                                "转录流水线 mode=%s workflow=%s asr_ms=%.2f slm_used=%s slm_ms=%.2f fallback_reason=%s",
                                mode_name,
                                recording_workflow.name,
                                asr_ms,
                                slm_used,
                                slm_ms,
                                slm_reason,
                            )
                            delivery_ready_at = time.perf_counter()
                            delivery_complete = threading.Event()

                            def deliver_dictation() -> bool:
                                nonlocal delivery_ms
                                delivery_ms = (
                                    time.perf_counter() - delivery_ready_at
                                ) * 1000.0
                                try:
                                    if auto_submit:
                                        return self._commit_text_and_submit(
                                            final_text,
                                            recording_focus_generation,
                                        )
                                    return self._commit_text(
                                        final_text,
                                        history_mode=mode_name,
                                    )
                                finally:
                                    delivery_complete.set()

                            idle(deliver_dictation)
                            # The input itself is still delivered asynchronously
                            # on the IBus main loop.  Waiting only in this worker
                            # lets metrics include real queue-to-commit delay
                            # without blocking a key event or the application.
                            outcome = (
                                "submitted"
                                if delivery_complete.wait(timeout=1.0)
                                else "delivery_timeout"
                            )
                        else:
                            outcome = "empty_asr"
                            logger.info(
                                "转录流水线 mode=%s asr_ms=%.2f slm_used=false slm_ms=0.00 fallback_reason=empty_asr_text",
                                mode_name,
                                asr_ms,
                            )
                            idle(
                                self._show_nonintrusive_error,
                                "没有识别到文字，请再说一次",
                                2400,
                            )
                    else:
                        outcome = "asr_failed"
                        error = result.get("error", "未知错误")
                        idle(self._show_error, error)
                finally:
                    # 删除临时文件
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
                    if long_mode or edit_mode or assistant_mode:
                        self._release_slm_for_session(recording_session_id)
                    if not auto_submit and not edit_mode and not assistant_mode:
                        idle(self._close_voice_status)

            except Exception as e:
                outcome = "exception"
                logger.error(f"转录失败: {e}")
                idle(self._show_error, str(e))
            finally:
                self._record_latency_sample(
                    mode_name,
                    capture_ms=capture_ms,
                    prepare_ms=prepare_ms,
                    asr_wait_ms=asr_wait_ms,
                    asr_ms=asr_ms,
                    slm_ms=slm_ms,
                    delivery_ms=delivery_ms,
                    total_ms=(time.perf_counter() - capture_stop_started) * 1000.0,
                    outcome=outcome,
                )

        threading.Thread(target=do_transcribe, daemon=True).start()

    def _update_preedit(self, text: str):
        """更新预编辑文本"""
        preedit = IBus.Text.new_from_string(text)
        self.update_preedit_text(preedit, len(text), True)

    @staticmethod
    def _clip_probe_text(text: str, limit: int = 48) -> str:
        """裁剪并清洗 probe 输出，避免回填文本过长"""
        cleaned = (text or "").replace("\n", "⏎").replace("\t", "⇥")
        cleaned = " ".join(cleaned.split())
        if len(cleaned) <= limit:
            return cleaned
        return f"{cleaned[:limit]}..."

    @staticmethod
    def _extract_sentence_window(text: str, cursor_pos: int) -> tuple[str, str]:
        """提取当前句与上一句（宽松规则，面向调试）"""
        if not text:
            return "", ""

        delimiters = set("。！？!?；;.\n")
        spans: list[tuple[int, int]] = []
        start = 0
        for idx, ch in enumerate(text):
            if ch in delimiters:
                end = idx + 1
                if end > start:
                    spans.append((start, end))
                start = end
        if start < len(text):
            spans.append((start, len(text)))
        if not spans:
            return text.strip(), ""

        cursor = max(0, min(cursor_pos, len(text)))
        current_idx = len(spans) - 1
        for i, (seg_start, seg_end) in enumerate(spans):
            if seg_start <= cursor <= seg_end:
                current_idx = i
                break

        cur_start, cur_end = spans[current_idx]
        current_sentence = text[cur_start:cur_end].strip()

        previous_sentence = ""
        if current_idx > 0:
            prev_start, prev_end = spans[current_idx - 1]
            previous_sentence = text[prev_start:prev_end].strip()

        return current_sentence, previous_sentence

    def _probe_surrounding_text(self):
        """调试：读取 surrounding text 并回填到当前输入框"""
        try:
            ibus_text, cursor_pos, anchor_pos = self.get_surrounding_text()
            surrounding = ibus_text.get_text() if ibus_text else ""

            text_len = len(surrounding)
            cursor = max(0, min(int(cursor_pos), text_len))
            anchor = max(0, min(int(anchor_pos), text_len))

            selected = ""
            if anchor != cursor:
                sel_start, sel_end = sorted((anchor, cursor))
                selected = surrounding[sel_start:sel_end]

            current_sentence, previous_sentence = self._extract_sentence_window(surrounding, cursor)
            has_surrounding_cap = bool(
                self._client_capabilities & int(IBus.Capabilite.SURROUNDING_TEXT)
            )

            probe_text = (
                "[VT-SURR "
                f"cap={int(has_surrounding_cap)} len={text_len} cursor={cursor} anchor={anchor} "
                f"prev='{self._clip_probe_text(previous_sentence)}' "
                f"cur='{self._clip_probe_text(current_sentence)}' "
                f"sel='{self._clip_probe_text(selected)}' "
                f"all='{self._clip_probe_text(surrounding, 72)}']"
            )
            logger.info(
                "SURROUNDING_PROBE cap=%d len=%d cursor=%d anchor=%d prev_len=%d cur_len=%d sel_len=%d",
                int(has_surrounding_cap),
                text_len,
                cursor,
                anchor,
                len(previous_sentence),
                len(current_sentence),
                len(selected),
            )
            self._commit_text(probe_text, mutation_source="diagnostic")
        except Exception as exc:
            logger.warning("SURROUNDING_PROBE failed: %s", exc)
            self._commit_text(
                f"[VT-SURR error='{self._clip_probe_text(str(exc), 64)}']",
                mutation_source="diagnostic",
            )

    def _clear_preedit(self):
        """清除预编辑文本"""
        self.update_preedit_text(IBus.Text.new_from_string(""), 0, False)
        self._clear_auxiliary_text()
        return False  # 用于GLib.timeout_add

    def _copy_to_clipboard(self, text: str):
        """将文本写入系统剪贴板（Wayland wl-copy 或 xclip）"""
        try:
            if shutil.which("wl-copy"):
                p = subprocess.Popen(["wl-copy"], stdin=subprocess.PIPE)
                p.communicate(input=text.encode("utf-8"))
                return True
            if shutil.which("xclip"):
                p = subprocess.Popen(["xclip", "-selection", "clipboard"], stdin=subprocess.PIPE)
                p.communicate(input=text.encode("utf-8"))
                return True
        except Exception as exc:
            logger.warning("写入剪贴板失败: %s", exc)
        return False

    def _assistant_focus_matches(self, expected_focus_generation: int) -> bool:
        return bool(
            self._is_engine_active()
            and self._focus_generation == int(expected_focus_generation)
        )

    def _preserve_assistant_result_after_focus_change(self, text: str) -> bool:
        self._status_indicator.close()
        if self._copy_to_clipboard(text):
            self._show_nonintrusive_error(
                "焦点已变化，AI 结果未上屏，已复制到剪贴板",
                3500,
            )
        else:
            self._show_nonintrusive_error(
                "焦点已变化，AI 结果未上屏",
                3500,
            )
        return False

    def _replace_assistant_result(
        self,
        replacement: str,
        snapshot: SurroundingSnapshot,
        expected_focus_generation: int,
        hint: str = "Ask AI 完成",
    ) -> bool:
        """Replace exactly the selection captured when Ask AI started."""

        if not self._assistant_focus_matches(expected_focus_generation):
            return self._preserve_assistant_result_after_focus_change(replacement)

        text = snapshot.text or ""
        cursor = max(0, min(int(snapshot.cursor_pos), len(text)))
        anchor = max(0, min(int(snapshot.anchor_pos), len(text)))
        start, end = sorted((cursor, anchor))
        if end > start:
            new_text = text[:start] + replacement + text[end:]
        else:
            # This path is only reachable when ask_requires_selection=false.
            new_text = replacement

        return self._replace_surrounding_text(
            new_text,
            text,
            cursor,
            True,
            hint,
        )

    def _commit_assistant_result(
        self,
        text: str,
        expected_focus_generation: int,
        hint: str,
        history_mode: str = "unknown",
    ) -> bool:
        """Commit an assistant result only to the original active input field."""

        if not self._assistant_focus_matches(expected_focus_generation):
            return self._preserve_assistant_result_after_focus_change(text)
        # The assistant-specific completion status below replaces the
        # recognition status; avoid one redundant notification round trip.
        self._commit_text(
            text,
            show_completion=False,
            history_mode=history_mode,
        )
        if hint:
            GLib.timeout_add(30, self._show_hint, hint, 1200)
        return False

    def _commit_text(
        self,
        text: str,
        mutation_source: str = "app_commit",
        show_completion: bool = True,
        history_mode: str = "unknown",
    ):
        """提交文本到应用；若无焦点则备选复制到剪贴板"""
        # Voice/assistant commits are not backed by a Rime raw-code prefix, so
        # they must terminate keyboard-context ranking across the boundary.
        reset_rime_context = getattr(self, "_reset_rime_context", None)
        if callable(reset_rime_context):
            reset_rime_context()
        # Commit before touching external status UI.  A slow notification
        # service must never sit in front of the user's recognized text.
        self._clear_preedit()

        # 即使失去焦点也尝试 commit
        try:
            self.commit_text(IBus.Text.new_from_string(text))
        except Exception as exc:
            logger.warning("Direct commit_text 失败: %s", exc)

        # 保底逻辑：如果当前应用无焦点，同时复制一份到系统剪贴板，确保万无一失！
        if not self._has_focus:
            if self._copy_to_clipboard(text):
                logger.info(
                    "无窗口焦点，已将语音识别文本复制到剪贴板: len=%d text=<redacted>",
                    len(text or ""),
                )
                self._update_auxiliary_status("📋 文本已复制到剪贴板(Ctrl+V)")
                GLib.timeout_add(3000, self._clear_auxiliary_text)

        if mutation_source == "voice_edit":
            self._last_text_change_source = "voice_edit"
        else:
            self._last_text_change_source = "app_commit"
            self._last_internal_edit_text = None
            if mutation_source == "app_commit":
                self._dictation_history.remember(text, history_mode)
        logger.info("已提交文本: len=%d text=<redacted>", len(text or ""))
        if (
            show_completion
            and self._has_focus
            and mutation_source != "voice_edit"
        ):
            self._show_hint("文字已输入", 700)
        return False

    def _commit_text_and_submit(self, text: str, expected_focus_generation: int) -> bool:
        """Commit recognized text and press Enter for Alt+3 mode."""
        target_is_active = (
            self._is_engine_active()
            and self._focus_generation == expected_focus_generation
        )
        # Alt+3 immediately replaces the recognition status with the sending
        # status, so skip the intermediate generic "文字已输入" notification.
        self._commit_text(
            text,
            show_completion=False,
            history_mode="submit",
        )

        if (
            not target_is_active
            or not self._is_engine_active()
            or self._focus_generation != expected_focus_generation
        ):
            logger.warning("Alt+3 自动发送已取消：输入焦点发生变化")
            self._show_nonintrusive_error("焦点已变化，已保留文字但未自动回车", 3000)
            return False

        self._show_voice_status(
            "↵ 正在自动发送",
            "VoCoType 将为你按下 Enter",
            "↵ 正在自动回车",
        )
        GLib.timeout_add(
            self._auto_submit_delay_ms,
            self._send_auto_submit_enter,
            expected_focus_generation,
        )
        return False

    def _send_auto_submit_enter(self, expected_focus_generation: Optional[int] = None) -> bool:
        """Send a safe press/release pair to the still-active input client."""
        focus_matches = (
            expected_focus_generation is None
            or self._focus_generation == expected_focus_generation
        )
        if not self._is_engine_active() or not focus_matches:
            logger.warning("Alt+3 自动回车前焦点发生变化，已取消")
            self._show_nonintrusive_error("焦点已变化，已取消自动回车", 3000)
            return False

        try:
            keyval = int(IBus.KEY_Return)
            keycode = self._keycode_for_keyval(keyval)
            release_mask = int(IBus.ModifierType.RELEASE_MASK)
            self.forward_key_event(keyval, keycode, 0)
            self.forward_key_event(keyval, keycode, release_mask)
            logger.info("Alt+3 自动回车已发送")
            self._show_hint("文字已输入并发送", 900)
        except Exception as exc:
            logger.warning("Alt+3 自动回车发送失败: %s", exc)
            self._show_nonintrusive_error("自动回车发送失败，请手动按 Enter", 3000)
            return False
        return False

    def _show_error(self, error: str):
        """显示错误信息"""
        return self._show_nonintrusive_error(error, 2600)
