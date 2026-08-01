"""Safe configuration editing and diagnostics for VoCoType settings UI."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

from .asr_capabilities import collect_asr_capabilities
from .config import DEFAULT_CONFIG, _merge_dict
from .secret_store import (
    DEFAULT_SECRET_PATH,
    SLM_API_KEY_NAME,
    normalize_secret_path,
    read_secret,
    secret_file_security_issue,
    write_private_json,
    write_secret,
)
from .restart_state import mark_restart_required
from .rule_editor import (
    MAX_CORRECTION_RULES,
    MAX_GLOSSARY_TERM_LENGTH,
    MAX_WORKFLOW_GLOSSARY,
    MAX_WORKFLOW_RULES,
    WORKFLOW_PROFILES,
    split_terms,
    validate_correction_rule,
    validate_workflow_rule,
)


DEFAULT_IBUS_CONFIG_PATH = "~/.config/vocotype/ibus.json"
MAX_IMPORT_BYTES = 2 * 1024 * 1024

_SENSITIVE_FIELD_PATTERN = re.compile(
    r"^(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|"
    r"client[_-]?secret|password|credential|authorization)$",
    flags=re.IGNORECASE,
)
_REDACTION_MARKERS = {"***", "<redacted>"}


@dataclass(frozen=True)
class ValidationIssue:
    level: str
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"level": self.level, "path": self.path, "message": self.message}


@dataclass(frozen=True)
class SecretMigrationResult:
    migrated: bool
    secret_path: str
    credential_source: str
    message: str


class ConfigValidationError(ValueError):
    def __init__(self, issues: Iterable[ValidationIssue]):
        self.issues = tuple(issues)
        super().__init__("VoCoType configuration validation failed")


def _issue(level: str, path: str, message: str) -> ValidationIssue:
    return ValidationIssue(level=level, path=path, message=message)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def validate_config(overrides: Any) -> list[ValidationIssue]:
    """Validate a user override document without exposing secret values."""

    if not isinstance(overrides, dict):
        return [_issue("error", "$", "配置文件顶层必须是 JSON 对象")]

    issues: list[ValidationIssue] = []
    effective = _merge_dict(DEFAULT_CONFIG, overrides)

    for section in (
        "hotkeys",
        "asr",
        "slm",
        "typing_assistant",
        "output",
        "ui",
        "vad",
        "workflows",
        "voice_commands",
        "corrections",
        "assistant",
    ):
        if section in overrides and not isinstance(overrides[section], dict):
            issues.append(_issue("error", section, "必须是 JSON 对象"))

    hotkeys = _mapping(effective.get("hotkeys"))
    assistant = _mapping(effective.get("assistant"))
    active_hotkey_names = [
        "ibus_normal_toggle",
        "ibus_long_toggle",
        "ibus_submit_toggle",
    ]
    if bool(assistant.get("enabled", False)):
        active_hotkey_names.extend(["ibus_ask_toggle", "ibus_translate_toggle"])

    seen: dict[str, str] = {}
    hotkey_pattern = re.compile(
        r"^(?:(?:ctrl|control|shift|alt|super|meta|win)\+){0,4}[^+\s]+$",
        flags=re.IGNORECASE,
    )
    for name in active_hotkey_names:
        value = hotkeys.get(name)
        path = f"hotkeys.{name}"
        if not isinstance(value, str) or not value.strip():
            issues.append(_issue("error", path, "快捷键不能为空"))
            continue
        normalized = value.strip().lower()
        if not hotkey_pattern.match(normalized):
            issues.append(_issue("error", path, "快捷键格式无效，例如 Alt+4"))
        if normalized in seen:
            issues.append(
                _issue("error", path, f"与 {seen[normalized]} 使用了相同快捷键")
            )
        else:
            seen[normalized] = path

    slm = _mapping(effective.get("slm"))
    typing_assistant = _mapping(effective.get("typing_assistant"))
    asr = _mapping(effective.get("asr"))
    raw_hotword = asr.get("hotword", "")
    if not isinstance(raw_hotword, str):
        issues.append(_issue("error", "asr.hotword", "当前版本只接受热词字符串"))
    elif len(raw_hotword) > 8000:
        issues.append(_issue("error", "asr.hotword", "热词配置最多 8000 个字符"))
    elif raw_hotword.strip():
        capabilities = collect_asr_capabilities(effective)
        if not capabilities.get("hotword_supported", False):
            issues.append(
                _issue(
                    "warning",
                    "asr.hotword",
                    "已配置热词，但当前 ASR 模型/运行时不会应用；请使用个人纠错表",
                )
            )

    provider = str(slm.get("provider", "remote")).strip().lower()
    if provider not in {"remote", "local", "local_ephemeral", "ephemeral"}:
        issues.append(_issue("error", "slm.provider", "仅支持 remote 或 local_ephemeral"))
    if provider == "remote" and bool(slm.get("enabled", False)):
        endpoint = str(slm.get("endpoint", "")).strip()
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            issues.append(_issue("error", "slm.endpoint", "远程地址必须是 http(s) URL"))
    remote_max_inflight = slm.get("remote_max_inflight", 2)
    if (
        isinstance(remote_max_inflight, bool)
        or not isinstance(remote_max_inflight, int)
        or not 1 <= remote_max_inflight <= 4
    ):
        issues.append(
            _issue("error", "slm.remote_max_inflight", "必须是 1–4 的整数")
        )

    prompt_profile = str(slm.get("prompt_profile", "legacy")).strip().lower()
    if prompt_profile not in {"legacy", "safe", "chat", "email", "code"}:
        issues.append(_issue("error", "slm.prompt_profile", "未知提示词模式"))
    prompt_file = str(slm.get("prompt_file", "") or "").strip()
    if prompt_file and not Path(os.path.expanduser(prompt_file)).is_file():
        issues.append(_issue("warning", "slm.prompt_file", "提示词文件当前不存在"))

    api_key_env = str(slm.get("api_key_env", "") or "").strip()
    if api_key_env and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", api_key_env):
        issues.append(_issue("error", "slm.api_key_env", "环境变量名称无效"))
    raw_slm = _mapping(overrides.get("slm"))
    if str(raw_slm.get("api_key", "") or "").strip():
        issues.append(
            _issue(
                "warning",
                "slm.api_key",
                "检测到主配置中的明文密钥；建议使用设置程序一键迁移到安全存储",
            )
        )
    configured_secret_path = str(raw_slm.get("api_key_file", "") or "").strip()
    secret_path = normalize_secret_path(configured_secret_path or DEFAULT_SECRET_PATH)
    if configured_secret_path:
        secret_issue = secret_file_security_issue(secret_path)
        if secret_issue == "missing":
            if not str(raw_slm.get("api_key", "") or "").strip():
                issues.append(_issue("warning", "slm.api_key_file", "密钥文件当前不存在"))
        elif secret_issue:
            issues.append(
                _issue(
                    "error",
                    "slm.api_key_file",
                    f"密钥文件安全检查失败：{secret_issue}",
                )
            )
        elif not read_secret(secret_path, SLM_API_KEY_NAME):
            issues.append(_issue("warning", "slm.api_key_file", "密钥文件中没有 SLM 密钥"))

    if bool(assistant.get("enabled", False)):
        if not bool(slm.get("enabled", False)):
            issues.append(_issue("error", "assistant.enabled", "AI 助手需要先启用 SLM"))
        target = str(assistant.get("translation_target", "") or "").strip()
        if not target:
            issues.append(_issue("error", "assistant.translation_target", "目标语言不能为空"))
        try:
            max_source = int(assistant.get("max_source_chars", 12000))
            if not 256 <= max_source <= 100000:
                raise ValueError
        except (TypeError, ValueError):
            issues.append(
                _issue("error", "assistant.max_source_chars", "必须是 256–100000 的整数")
            )
        try:
            max_chars = int(assistant.get("max_output_chars", 8000))
            if not 256 <= max_chars <= 50000:
                raise ValueError
        except (TypeError, ValueError):
            issues.append(
                _issue("error", "assistant.max_output_chars", "必须是 256–50000 的整数")
            )

    if bool(typing_assistant.get("enabled", False)) and not bool(
        slm.get("enabled", False)
    ):
        issues.append(
            _issue(
                "error",
                "typing_assistant.enabled",
                "实体键盘 AI 纠错需要先启用 SLM/LLM",
            )
        )

    output = _mapping(effective.get("output"))
    if not isinstance(output.get("persist_history", False), bool):
        issues.append(
            _issue("error", "output.persist_history", "必须是 true 或 false")
        )
    for key, lower, upper in (
        ("max_history", 1, 100),
        ("persistent_history_limit", 1, 1000),
    ):
        value = output.get(key)
        try:
            if isinstance(value, bool):
                raise ValueError
            if isinstance(value, int):
                numeric_value = value
            elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
                numeric_value = int(value.strip())
            else:
                raise ValueError
            if not lower <= numeric_value <= upper:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            issues.append(
                _issue(
                    "error",
                    f"output.{key}",
                    f"必须是 {lower}–{upper} 的整数",
                )
            )
    history_file = output.get("history_file", DEFAULT_CONFIG["output"]["history_file"])
    if (
        not isinstance(history_file, str)
        or not history_file.strip()
        or len(history_file) > 4096
        or "\x00" in history_file
    ):
        issues.append(
            _issue("error", "output.history_file", "历史文件路径无效")
        )

    ui = _mapping(effective.get("ui"))
    if str(ui.get("status_style", "auto")).lower() not in {
        "auto",
        "overlay",
        "notification",
    }:
        issues.append(_issue("error", "ui.status_style", "仅支持 auto/overlay/notification"))

    vad = _mapping(effective.get("vad"))
    if not isinstance(vad.get("auto_stop_enabled", False), bool):
        issues.append(
            _issue("error", "vad.auto_stop_enabled", "必须是 true 或 false")
        )
    try:
        silence_ms = int(vad.get("auto_stop_silence_ms", 900))
        if not 400 <= silence_ms <= 5000:
            raise ValueError
    except (TypeError, ValueError):
        issues.append(
            _issue("error", "vad.auto_stop_silence_ms", "必须是 400–5000 的整数")
        )
    try:
        max_recording_ms = int(vad.get("auto_stop_max_recording_ms", 120000))
        if not 10000 <= max_recording_ms <= 600000:
            raise ValueError
    except (TypeError, ValueError):
        issues.append(
            _issue(
                "error",
                "vad.auto_stop_max_recording_ms",
                "必须是 10000–600000 的整数",
            )
        )
    try:
        start_threshold = float(vad.get("start_threshold", 0.02))
        stop_threshold = float(vad.get("stop_threshold", 0.01))
        if not math.isfinite(start_threshold) or not math.isfinite(stop_threshold):
            raise ValueError
        if not 0.001 <= start_threshold <= 0.5:
            raise ValueError
        if not 0.0005 <= stop_threshold <= start_threshold:
            raise ValueError
    except (TypeError, ValueError):
        issues.append(
            _issue("error", "vad.start_threshold", "语音阈值范围或迟滞关系无效")
        )
    try:
        min_speech_ms = int(vad.get("min_speech_ms", 300))
        if not 100 <= min_speech_ms <= 3000:
            raise ValueError
    except (TypeError, ValueError):
        issues.append(
            _issue("error", "vad.min_speech_ms", "必须是 100–3000 的整数")
        )

    workflows = _mapping(effective.get("workflows"))
    default_profile = str(workflows.get("default_profile", "") or "").strip().lower()
    if default_profile and default_profile not in WORKFLOW_PROFILES:
        issues.append(
            _issue("error", "workflows.default_profile", "未知的默认提示词模式")
        )
    try:
        split_terms(
            workflows.get("glossary", []),
            label="工作流默认术语",
            maximum=MAX_WORKFLOW_GLOSSARY,
            maximum_length=MAX_GLOSSARY_TERM_LENGTH,
        )
    except ValueError as exc:
        issues.append(_issue("error", "workflows.glossary", str(exc)))
    if not isinstance(workflows.get("rules", []), list):
        issues.append(_issue("error", "workflows.rules", "必须是规则列表"))
    else:
        workflow_rules = workflows.get("rules", [])
        if len(workflow_rules) > MAX_WORKFLOW_RULES:
            issues.append(
                _issue(
                    "error",
                    "workflows.rules",
                    f"最多支持 {MAX_WORKFLOW_RULES} 条工作流规则",
                )
            )
        for index, rule in enumerate(workflow_rules[:MAX_WORKFLOW_RULES]):
            try:
                validate_workflow_rule(rule, index)
            except ValueError as exc:
                issues.append(
                    _issue("error", f"workflows.rules[{index}]", str(exc))
                )

    corrections = _mapping(effective.get("corrections"))
    if not isinstance(corrections.get("rules", []), list):
        issues.append(_issue("error", "corrections.rules", "必须是纠错规则列表"))
    else:
        correction_rules = corrections.get("rules", [])
        if len(correction_rules) > MAX_CORRECTION_RULES:
            issues.append(
                _issue(
                    "error",
                    "corrections.rules",
                    f"最多支持 {MAX_CORRECTION_RULES} 条纠错规则",
                )
            )
        for index, rule in enumerate(correction_rules[:MAX_CORRECTION_RULES]):
            try:
                validate_correction_rule(rule)
            except ValueError as exc:
                issues.append(
                    _issue("error", f"corrections.rules[{index}]", str(exc))
                )

    return issues


def _is_sensitive_field(key: Any) -> bool:
    return bool(_SENSITIVE_FIELD_PATTERN.fullmatch(str(key or "").strip()))


def _transform_secrets(value: Any, *, omit: bool) -> Any:
    if isinstance(value, dict):
        transformed: dict[str, Any] = {}
        for key, item in value.items():
            # api_key_file is intentionally treated as private metadata even
            # though its value is a path rather than the credential itself.
            sensitive = _is_sensitive_field(key) or str(key).lower() == "api_key_file"
            if sensitive:
                if not omit and item not in (None, ""):
                    transformed[key] = "***"
                continue
            transformed[key] = _transform_secrets(item, omit=omit)
        return transformed
    if isinstance(value, list):
        return [_transform_secrets(item, omit=omit) for item in value]
    return copy.deepcopy(value)


def _drop_redaction_markers(value: Any) -> Any:
    """Remove placeholder credentials so they cannot overwrite a real one."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if (
                (_is_sensitive_field(key) or str(key).lower() == "api_key_file")
                and isinstance(item, str)
                and item.strip().lower() in _REDACTION_MARKERS
            ):
                continue
            cleaned[key] = _drop_redaction_markers(item)
        return cleaned
    if isinstance(value, list):
        return [_drop_redaction_markers(item) for item in value]
    return copy.deepcopy(value)


def redact_config(config: Any) -> Any:
    """Return a deep copy safe for diagnostics and screenshots."""

    return _transform_secrets(config, omit=False)


def diff_config(before: Any, after: Any, prefix: str = "") -> list[dict[str, Any]]:
    """Return a redaction-ready list of leaf changes between two documents."""
    if isinstance(before, dict) and isinstance(after, dict):
        changes: list[dict[str, Any]] = []
        keys = sorted(set(before) | set(after))
        for key in keys:
            path = f"{prefix}.{key}" if prefix else str(key)
            changes.extend(diff_config(before.get(key), after.get(key), path))
        return changes
    if isinstance(before, list) and isinstance(after, list):
        if before == after:
            return []
        return [{"path": prefix, "before": before, "after": after}]
    if before != after:
        return [{"path": prefix, "before": before, "after": after}]
    return []


class UserConfigStore:
    """Load and atomically update one VoCoType JSON override file."""

    def __init__(self, path: str = DEFAULT_IBUS_CONFIG_PATH) -> None:
        self.path = Path(os.path.expanduser(path)).resolve()

    def load_overrides(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        with self.path.open("r", encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict):
            raise ConfigValidationError(validate_config(data))
        return data

    def load_effective(self) -> dict[str, Any]:
        return _merge_dict(DEFAULT_CONFIG, self.load_overrides())

    def preview(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Build a redacted change preview without writing anything."""
        if not isinstance(patch, dict):
            raise TypeError("configuration patch must be a mapping")
        before = self.load_overrides()
        after = _merge_dict(before, patch)
        issues = validate_config(after)
        redacted_before = redact_config(before)
        redacted_after = redact_config(after)
        return {
            "before": redacted_before,
            "after": redacted_after,
            "changes": diff_config(redacted_before, redacted_after),
            "issues": [item.to_dict() for item in issues],
        }

    @staticmethod
    def _prepare_import(
        document: Any,
        current: dict[str, Any],
        *,
        include_secrets: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(document, dict):
            raise ValueError("导入文件顶层必须是 JSON 对象")
        incoming = copy.deepcopy(document)
        if not include_secrets:
            incoming = _transform_secrets(incoming, omit=True)
        else:
            # A redacted export must never overwrite an existing credential
            # with a literal placeholder, even during an explicit secret import.
            incoming = _drop_redaction_markers(incoming)
        return _merge_dict(current, incoming)

    @staticmethod
    def _load_import_document(source: str) -> tuple[Path, dict[str, Any], str]:
        source_path = Path(os.path.expanduser(source)).resolve()
        size = source_path.stat().st_size
        if size > MAX_IMPORT_BYTES:
            raise ValueError(f"导入文件不能超过 {MAX_IMPORT_BYTES // 1024 // 1024} MiB")
        raw = source_path.read_bytes()
        if len(raw) > MAX_IMPORT_BYTES:
            raise ValueError(f"导入文件不能超过 {MAX_IMPORT_BYTES // 1024 // 1024} MiB")
        try:
            document = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise ValueError("导入文件必须使用 UTF-8 编码") from exc
        if not isinstance(document, dict):
            raise ValueError("导入文件顶层必须是 JSON 对象")
        fingerprint = hashlib.sha256(raw).hexdigest()
        return source_path, document, fingerprint

    @staticmethod
    def _import_preview(
        source_path: Path,
        fingerprint: str,
        current: dict[str, Any],
        imported: dict[str, Any],
    ) -> dict[str, Any]:
        before = redact_config(current)
        after = redact_config(imported)
        issues = validate_config(imported)
        return {
            "source": str(source_path),
            "fingerprint": fingerprint,
            "before": before,
            "after": after,
            "changes": diff_config(before, after),
            "issues": [item.to_dict() for item in issues],
        }

    def export(self, destination: str, *, include_secrets: bool = False) -> Path:
        """Export an owner-only configuration document (secrets omitted by default)."""
        target = Path(os.path.expanduser(destination)).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        document = self.load_overrides()
        if not include_secrets:
            document = _transform_secrets(document, omit=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(document, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
            temporary = None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass
        return target

    def preview_import(
        self,
        source: str,
        *,
        include_secrets: bool = False,
    ) -> dict[str, Any]:
        source_path, document, fingerprint = self._load_import_document(source)
        current = self.load_overrides()
        imported = self._prepare_import(
            document,
            current,
            include_secrets=include_secrets,
        )
        return self._import_preview(
            source_path,
            fingerprint,
            current,
            imported,
        )

    def apply_import(
        self,
        source: str,
        *,
        include_secrets: bool = False,
        expected_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        source_path, document, fingerprint = self._load_import_document(source)
        if expected_fingerprint is not None and fingerprint != expected_fingerprint:
            raise ValueError("导入文件在预览后发生了变化，请重新预览")
        current = self.load_overrides()
        imported = self._prepare_import(
            document,
            current,
            include_secrets=include_secrets,
        )
        preview = self._import_preview(
            source_path,
            fingerprint,
            current,
            imported,
        )
        errors = [item for item in preview["issues"] if item["level"] == "error"]
        if errors:
            raise ConfigValidationError(
                [ValidationIssue(**item) for item in errors]
            )
        self.save(imported)
        return preview

    @property
    def backup_path(self) -> Path:
        return self.path.with_suffix(self.path.suffix + ".bak")

    @property
    def pre_rollback_backup_path(self) -> Path:
        return self.path.with_suffix(self.path.suffix + ".pre-rollback.bak")

    def backup(self) -> Path:
        """Create an explicit owner-only backup of the current config."""
        if not self.path.exists():
            raise FileNotFoundError(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.path, self.backup_path)
        os.chmod(self.backup_path, 0o600)
        return self.backup_path

    def rollback(self) -> Path:
        """Restore the last backup while preserving the current file first."""
        if not self.backup_path.exists():
            raise FileNotFoundError(self.backup_path)
        with self.backup_path.open("r", encoding="utf-8") as stream:
            backup = json.load(stream)
        issues = validate_config(backup)
        errors = [item for item in issues if item.level == "error"]
        if errors:
            raise ConfigValidationError(errors)
        if self.path.exists():
            shutil.copy2(self.path, self.pre_rollback_backup_path)
            os.chmod(self.pre_rollback_backup_path, 0o600)
        self.save(backup, create_backup=False)
        return self.pre_rollback_backup_path

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise TypeError("configuration patch must be a mapping")
        updated = _merge_dict(self.load_overrides(), patch)
        self.save(updated)
        return updated

    def save(self, overrides: dict[str, Any], *, create_backup: bool = True) -> None:
        issues = validate_config(overrides)
        errors = [item for item in issues if item.level == "error"]
        if errors:
            raise ConfigValidationError(errors)

        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temp_path = Path(stream.name)
                json.dump(overrides, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp_path, 0o600)
            if create_backup and self.path.exists():
                shutil.copy2(self.path, self.backup_path)
                os.chmod(self.backup_path, 0o600)
            os.replace(temp_path, self.path)
            temp_path = None
            try:
                mark_restart_required(
                    "输入法配置已保存",
                    config_path=self.path,
                )
            except OSError:
                # A status marker must never turn a successful config write
                # into a reported failure.
                pass
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except FileNotFoundError:
                    pass


def credential_status(overrides: dict[str, Any]) -> dict[str, Any]:
    """Describe the active credential source without returning any secret."""

    effective = _merge_dict(DEFAULT_CONFIG, overrides if isinstance(overrides, dict) else {})
    slm = _mapping(effective.get("slm"))
    env_name = str(slm.get("api_key_env", "VOCOTYPE_SLM_API_KEY") or "").strip()
    secret_path = normalize_secret_path(str(slm.get("api_key_file", DEFAULT_SECRET_PATH)))
    issue = secret_file_security_issue(secret_path)
    if env_name and os.environ.get(env_name, ""):
        source = "environment"
    elif not issue and read_secret(secret_path, SLM_API_KEY_NAME):
        source = "secret_file"
    elif str(slm.get("api_key", "") or "").strip():
        source = "inline_legacy"
    else:
        source = "none"
    return {
        "configured": source != "none",
        "source": source,
        "environment_name": env_name,
        "secret_path": str(secret_path),
        "secret_file_security": issue or "ok",
    }


def migrate_inline_api_key(
    config_path: str = DEFAULT_IBUS_CONFIG_PATH,
    secret_path: Optional[str] = None,
) -> SecretMigrationResult:
    """Move a legacy inline API key into an owner-only JSON secret file."""

    store = UserConfigStore(config_path)
    overrides = store.load_overrides()
    raw_slm = _mapping(overrides.get("slm"))
    inline_key = str(raw_slm.get("api_key", "") or "").strip()
    if secret_path is None:
        secret_path = str(raw_slm.get("api_key_file", "") or "").strip()
    if not secret_path:
        secret_path = DEFAULT_SECRET_PATH
    resolved_secret = normalize_secret_path(secret_path)
    if not inline_key:
        status = credential_status(overrides)
        return SecretMigrationResult(
            migrated=False,
            secret_path=str(resolved_secret),
            credential_source=str(status["source"]),
            message="主配置中没有需要迁移的明文密钥",
        )

    write_secret(resolved_secret, SLM_API_KEY_NAME, inline_key)
    if read_secret(resolved_secret, SLM_API_KEY_NAME) != inline_key:
        raise RuntimeError("安全密钥文件写入校验失败")

    updated = copy.deepcopy(overrides)
    updated_slm = dict(_mapping(updated.get("slm")))
    updated_slm.pop("api_key", None)
    updated_slm["api_key_file"] = str(resolved_secret)
    updated["slm"] = updated_slm
    store.save(updated)

    # UserConfigStore intentionally backs up before every save. Scrub the
    # legacy inline credential from that backup as well so migration does not
    # leave a second plaintext copy behind.
    backup_path = store.path.with_suffix(store.path.suffix + ".bak")
    if backup_path.exists():
        try:
            backup_payload = json.loads(backup_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            backup_payload = {}
        if isinstance(backup_payload, dict):
            backup_slm = dict(_mapping(backup_payload.get("slm")))
            backup_slm.pop("api_key", None)
            backup_slm["api_key_file"] = str(resolved_secret)
            backup_payload["slm"] = backup_slm
            write_private_json(backup_path, backup_payload)

    verified = store.load_overrides()
    if str(_mapping(verified.get("slm")).get("api_key", "") or "").strip():
        raise RuntimeError("主配置中的明文密钥未能清除")
    status = credential_status(verified)
    if status["source"] != "secret_file" and not os.environ.get(
        str(status.get("environment_name", "")), ""
    ):
        raise RuntimeError("迁移后无法从安全存储读取密钥")
    return SecretMigrationResult(
        migrated=True,
        secret_path=str(resolved_secret),
        credential_source=str(status["source"]),
        message="密钥已迁移到仅当前用户可读的安全存储",
    )


def runtime_diagnostics(config_path: str = DEFAULT_IBUS_CONFIG_PATH) -> dict[str, Any]:
    """Collect bounded, secret-free diagnostics for the settings window."""

    path = Path(os.path.expanduser(config_path)).resolve()
    process_lines: list[str] = []
    try:
        result = subprocess.run(
            # Bracket the first character so pgrep does not report the
            # diagnostic command itself.
            ["pgrep", "-af", "[v]ocotype/ibus/main.py --ibus"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
        process_lines = [
            _redact_process_line(line)
            for line in result.stdout.splitlines()
            if line.strip()
        ][:4]
    except Exception:
        pass

    diagnostics = {
        "config_path": str(path),
        "config_exists": path.is_file(),
        "python": sys.executable,
        "python_version": platform.python_version(),
        "desktop": os.environ.get("XDG_CURRENT_DESKTOP", ""),
        "session_type": os.environ.get("XDG_SESSION_TYPE", ""),
        "wayland_display": bool(os.environ.get("WAYLAND_DISPLAY")),
        "ibus_processes": process_lines,
        "overlay_script": str(Path(__file__).resolve().parents[1] / "ibus" / "status_overlay.py"),
    }
    try:
        overrides = UserConfigStore(str(path)).load_overrides()
        effective = _merge_dict(DEFAULT_CONFIG, overrides)
        slm = _mapping(effective.get("slm"))
        ui = _mapping(effective.get("ui"))
        diagnostics["credential"] = credential_status(overrides)
        diagnostics["slm_enabled"] = bool(slm.get("enabled", False))
        diagnostics["status_style"] = str(
            ui.get("status_style", "notification") or "notification"
        )
        diagnostics["external_status"] = bool(ui.get("external_status", True))
    except Exception as exc:
        diagnostics["credential"] = {"configured": False, "source": "error", "error": str(exc)}
        diagnostics["slm_enabled"] = False
        diagnostics["status_style"] = "notification"
        diagnostics["external_status"] = True
    return diagnostics


def _redact_process_line(line: str) -> str:
    """Remove common credential-shaped command-line values from diagnostics."""
    text = str(line or "")
    text = re.sub(
        r"(?i)(--?(?:api[-_]?key|token|authorization)(?:=|\s+))\S+",
        r"\1<redacted>",
        text,
    )
    text = re.sub(
        r"(?i)((?:api[-_]?key|token|authorization)\s*[=:])\s*\S+",
        r"\1<redacted>",
        text,
    )
    return text
