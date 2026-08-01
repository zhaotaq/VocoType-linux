"""Configuration helpers for the speak-keyboard runtime."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Dict, Optional


DEFAULT_CONFIG: Dict[str, Any] = {
    "hotkeys": {
        "toggle": "f2",
        "ptt_key": "F9",
        "ptt_fallback_keycode": 67,
        "ptt_hold_threshold_ms": 0,
        "long_mode_modifier": "Shift",
        "ibus_normal_toggle": "Alt+1",
        "ibus_long_toggle": "Alt+2",
        "ibus_submit_toggle": "Alt+3",
        "ibus_ask_toggle": "Alt+4",
        "ibus_translate_toggle": "Alt+5",
    },
    "audio": {
        "sample_rate": 16000,
        "block_ms": 20,
        "device": None,
        # 单次录音的最大大小（字节），默认20MB
        # 达到此限制后将自动停止录音并开始转录
        "max_session_bytes": 20 * 1024 * 1024,
        # 音频流启动后等待第一帧的最长时间；只用于发现失联设备，
        # 正常设备通常在一个 block 内返回，因此不会增加热路径延迟。
        "preflight_timeout_ms": 250,
    },
    "rime": {
        # VoCoType has one canonical Rime data source.  The legacy VoCoType
        # directory is only consulted when this canonical directory is absent;
        # live directories are never merged implicitly.
        "user_data_dir": "~/.config/ibus/rime",
        "legacy_user_data_dirs": ["~/.config/vocotype/rime"],
        "schema": "rime_ice",
        "log_dir": "~/.local/share/vocotype/rime",
        "learning": {
            "enabled": True,
            "sentence": True,
        },
        # Reuse a second local Rime session to rank split commits with the same
        # phrase dictionary (cuobie + zi -> 错别字; hai + zi -> 孩子).
        "contextual_ranking": {
            "enabled": True,
            "max_previous_chars": 12,
            "max_code_chars": 48,
            "ttl_ms": 5000,
        },
        # The official Wanxiang model is optional and roughly 400 MiB.  Keep
        # it opt-in; a missing model always falls back to ordinary Rime.
        "grammar": {
            "enabled": False,
            "language": "wanxiang-lts-zh-hans",
            "model_file": "wanxiang-lts-zh-hans.gram",
        },
    },
    "vad": {
        "start_threshold": 0.02,
        "stop_threshold": 0.01,
        "min_speech_ms": 300,
        "min_silence_ms": 200,
        "pad_ms": 200,
        # Optional one-press dictation: after speech and sustained silence,
        # stop the toggle recording automatically.  Disabled on upgrade so
        # existing Alt+1/2/3 muscle memory is not changed without consent.
        "auto_stop_enabled": False,
        "auto_stop_silence_ms": 900,
        "auto_stop_max_recording_ms": 120000,
    },
    "asr": {
        "use_vad": False,
        "use_punc": True,
        "normalize_chinese_numbers": True,
        "language": "zh",
        "hotword": "",
        "batch_size_s": 60.0,
        "log_text": False,
        "preload": True,
    },
    "slm": {
        "enabled": False,
        "provider": "remote",
        "endpoint": "http://127.0.0.1:18080/v1/chat/completions",
        "model": "Qwen/Qwen3.5-0.8B",
        "timeout_ms": 12000,
        # Allow a newer assistant request to proceed while one older remote
        # call is still returning. The small bound protects quotas/memory.
        "remote_max_inflight": 2,
        # local_ephemeral 仅在长句模式下预加载，润色完成后释放模型
        "warmup_timeout_ms": 90000,
        # 空闲保活时长：长句结束后保留模型，便于连续输入复用
        "keepalive_ms": 60000,
        # 松键后最多额外等待模型就绪时长（避免长时间卡住）
        "ready_wait_ms": 2000,
        "local_model": "Qwen/Qwen3.5-0.8B",
        "local_python": "",
        "local_device": "cpu",
        "local_dtype": "auto",
        "min_chars": 8,
        "max_tokens": 96,
        "temperature": 0.0,
        "top_p": 0.9,
        "top_k": 20,
        "enable_thinking": False,
        # SLM 失败时保留并提交原始 ASR 文本，避免一次语音完全丢失
        "fallback_to_original": True,
        # 提示词 profile 默认保持旧行为；safe/chat/email/code 可按需启用
        "prompt_profile": "legacy",
        # 可选：每行一个术语，或 JSON 数组；为空时不改变旧提示词
        "glossary": [],
        # 可选：用户自定义提示词文件路径，优先级高于 prompt_profile
        "prompt_file": "",
        "edit_enabled": True,
        "edit_max_tokens": 256,
        "api_key_env": "VOCOTYPE_SLM_API_KEY",
        "api_key_file": "~/.config/vocotype/secrets.json",
        "api_key": "",
    },
    "output": {
        "dedupe": True,
        "max_history": 5,
        "min_chars": 1,
        "method": "auto",
        "append_newline": False,
        "auto_submit_delay_ms": 120,
        # Persistence is opt-in because voice text can contain sensitive data.
        "persist_history": False,
        "history_file": "~/.local/state/vocotype/dictation-history.json",
        "persistent_history_limit": 50,
    },
    "ui": {
        "external_status": True,
        # Desktop notifications keep the status outside the input widget
        # without adding a GTK window to the low-latency input path.
        "status_style": "notification",
    },
    # Optional Typeless-style app workflows. Disabled to preserve the current
    # behavior until the user explicitly opts in.
    "workflows": {
        "enabled": False,
        "default_profile": "",
        "glossary": [],
        "rules": [],
    },
    "voice_commands": {
        "enabled": False,
        "apply_to_normal": True,
        "apply_to_long": True,
        "apply_to_submit": True,
        "embedded_markers": True,
        "standalone_commands": True,
    },
    "corrections": {
        "enabled": False,
        "rules": [],
    },
    "assistant": {
        # Alt+4 works as direct voice Q&A without a selection, and processes
        # only the selected fragment when a selection exists. It is opt-in
        # because the default SLM is disabled; zero-config defaults must be
        # internally valid and must not imply an unavailable AI service.
        "enabled": False,
        "ask_requires_selection": False,
        "translation_target": "English",
        "max_source_chars": 12000,
        "max_output_chars": 8000,
    },
    "typing_assistant": {
        # Candidate feature: the original Rime commit is always immediate.
        # AI work happens after a pause and is offered as a Tab-to-accept
        # suggestion.  Disabled on upgrade until explicitly enabled.
        "enabled": False,
        "mode": "suggest",
        "idle_ms": 900,
        "punctuation_idle_ms": 280,
        "min_chars": 3,
        "max_chars": 240,
        "max_context_chars": 80,
        "max_tokens": 192,
        "skip_terminal": True,
    },
    "logging": {"dir": "logs", "level": "INFO", "log_text": False},
}


def _merge_dict(base: Dict[str, Any], overrides: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge_dict(result[key], value)
        else:
            result[key] = value
    return result


def load_config(path: Optional[str] = None) -> Dict[str, Any]:
    """Load configuration from JSON file if provided, otherwise defaults."""

    config = dict(DEFAULT_CONFIG)
    if not path:
        return config

    expanded_path = os.path.expanduser(path)
    if not os.path.exists(expanded_path):
        raise FileNotFoundError(f"Config file not found: {expanded_path}")

    with open(expanded_path, "r", encoding="utf-8") as f:
        overrides = json.load(f)

    return _merge_dict(config, overrides)


def ensure_logging_dir(config: Dict[str, Any]) -> str:
    """Ensure the logging directory exists and return its absolute path.
    
    日志目录相对于项目根目录（main.py 所在目录），而不是当前工作目录。
    这样即使从其他目录运行脚本，日志也能正确保存到项目目录下。
    """
    log_dir = config["logging"].get("dir", "logs")
    
    # 如果已经是绝对路径，直接使用
    if os.path.isabs(log_dir):
        pass
    else:
        # 相对路径：基于项目根目录（向上两级到达项目根目录）
        # app/config.py -> app/ -> 项目根目录
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        log_dir = os.path.join(project_root, log_dir)
    
    os.makedirs(log_dir, exist_ok=True)
    return log_dir
