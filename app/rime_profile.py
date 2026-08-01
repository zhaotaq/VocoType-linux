"""Deterministic Rime profile selection and managed candidate patches.

The runtime resolver is intentionally read-only.  It selects one user-data
directory and never merges live Rime directories behind the user's back.
Candidate/lab tooling may apply :func:`apply_managed_patch` to a disposable
copy before starting a private IBus session.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence


DEFAULT_SCHEMA = "rime_ice"
DEFAULT_USER_DATA_DIR = "~/.config/ibus/rime"
LEGACY_USER_DATA_DIR = "~/.config/vocotype/rime"
DEFAULT_GRAMMAR_LANGUAGE = "wanxiang-lts-zh-hans"
DEFAULT_GRAMMAR_MODEL = "wanxiang-lts-zh-hans.gram"


@dataclass(frozen=True)
class RimeProfile:
    """Resolved, single-source Rime runtime profile."""

    user_data_dir: Path
    shared_data_dir: Optional[Path]
    log_dir: Path
    schema: str
    source: str
    legacy_dirs: tuple[Path, ...]
    learning_enabled: bool
    sentence_enabled: bool
    grammar_enabled: bool
    grammar_language: str
    grammar_model: str

    @property
    def grammar_model_path(self) -> Path:
        return self.user_data_dir / self.grammar_model

    @property
    def grammar_available(self) -> bool:
        return self.grammar_model_path.is_file()


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _expand(value: object, *, home: Path) -> Path:
    text = str(value or "").strip()
    if not text:
        raise ValueError("Rime 路径不能为空")
    if text == "~":
        return home
    if text.startswith("~/"):
        return home / text[2:]
    path = Path(text)
    return path if path.is_absolute() else home / path


def validate_grammar_model_name(value: object) -> str:
    """Accept one local ``.gram`` basename, never a path."""

    text = str(value or "").strip()
    path = Path(text)
    if (
        not text
        or path.is_absolute()
        or path.name != text
        or path.suffix != ".gram"
        or not path.stem
    ):
        raise ValueError("Rime 语法模型必须是纯 .gram 文件名")
    return text


def _read_selected_schema(user_data_dir: Path) -> str:
    user_yaml = user_data_dir / "user.yaml"
    try:
        content = user_yaml.read_text(encoding="utf-8")
    except OSError:
        return ""

    # Avoid requiring PyYAML in the hot IBus path.  Rime writes this value as a
    # plain scalar; accept optional quotes and ignore comments.
    for line in content.splitlines():
        key, separator, raw = line.partition(":")
        if separator and key.strip() == "previously_selected_schema":
            value = raw.split("#", 1)[0].strip().strip("\"'")
            if value and all(char.isalnum() or char in "_-" for char in value):
                return value
    return ""


def resolve_shared_data_dir(
    candidates: Sequence[Path] = (
        Path("/usr/share/rime-data"),
        Path("/usr/local/share/rime-data"),
    ),
) -> Optional[Path]:
    return next((path for path in candidates if path.is_dir()), None)


def resolve_rime_profile(
    config: Mapping[str, Any] | None,
    *,
    home: Path | None = None,
    shared_candidates: Sequence[Path] | None = None,
) -> RimeProfile:
    """Resolve exactly one Rime directory without writing to it.

    The canonical IBus directory wins when present.  The historical VoCoType
    directory is only a compatibility fallback when the canonical directory
    is absent; schema selection always comes from the chosen directory.
    """

    base_home = (home or Path.home()).expanduser().resolve()
    rime = _mapping(_mapping(config).get("rime"))
    configured_dir = str(rime.get("user_data_dir", DEFAULT_USER_DATA_DIR) or "").strip()
    canonical = _expand(configured_dir or DEFAULT_USER_DATA_DIR, home=base_home)
    legacy_values = rime.get("legacy_user_data_dirs", [LEGACY_USER_DATA_DIR])
    if isinstance(legacy_values, (str, Path)):
        legacy_values = [legacy_values]
    legacy_dirs = tuple(
        _expand(value, home=base_home)
        for value in legacy_values
        if str(value or "").strip()
    )

    explicit = "user_data_dir" in rime and bool(configured_dir)
    if canonical.is_dir() or explicit:
        user_data_dir = canonical
        source = "configured" if explicit else "canonical"
    else:
        fallback = next((path for path in legacy_dirs if path.is_dir()), None)
        user_data_dir = fallback or canonical
        source = "legacy_fallback" if fallback is not None else "canonical_missing"

    configured_schema = str(rime.get("schema", "") or "").strip()
    schema = configured_schema or _read_selected_schema(user_data_dir) or DEFAULT_SCHEMA
    if not all(char.isalnum() or char in "_-" for char in schema):
        schema = DEFAULT_SCHEMA

    learning = _mapping(rime.get("learning"))
    grammar = _mapping(rime.get("grammar"))
    log_value = rime.get("log_dir", "~/.local/share/vocotype/rime")
    shared = resolve_shared_data_dir(
        shared_candidates
        if shared_candidates is not None
        else (Path("/usr/share/rime-data"), Path("/usr/local/share/rime-data"))
    )

    try:
        grammar_model = validate_grammar_model_name(
            grammar.get("model_file", DEFAULT_GRAMMAR_MODEL)
        )
    except ValueError:
        grammar_model = DEFAULT_GRAMMAR_MODEL

    return RimeProfile(
        user_data_dir=user_data_dir,
        shared_data_dir=shared,
        log_dir=_expand(log_value, home=base_home),
        schema=schema,
        source=source,
        legacy_dirs=legacy_dirs,
        learning_enabled=bool(learning.get("enabled", True)),
        sentence_enabled=bool(learning.get("sentence", True)),
        grammar_enabled=bool(grammar.get("enabled", False)),
        grammar_language=(
            str(grammar.get("language", DEFAULT_GRAMMAR_LANGUAGE) or "").strip()
            or DEFAULT_GRAMMAR_LANGUAGE
        ),
        grammar_model=grammar_model,
    )


def managed_patch(profile: RimeProfile) -> dict[str, Any]:
    """Return the official-compatible patch for a disposable Rime profile."""

    patch: dict[str, Any] = {
        "translator/enable_user_dict": bool(profile.learning_enabled),
        "translator/enable_sentence": bool(profile.sentence_enabled),
    }
    if profile.grammar_enabled and profile.grammar_available:
        patch.update(
            {
                "grammar": {
                    "language": profile.grammar_language,
                    "collocation_max_length": 6,
                    "collocation_min_length": 3,
                    "collocation_penalty": -14,
                    "non_collocation_penalty": -6,
                    "weak_collocation_penalty": -100,
                    "rear_penalty": -20,
                },
                "translator/contextual_suggestions": False,
                "translator/max_homophones": 8,
            }
        )
    return patch


def apply_managed_patch(path: Path, profile: RimeProfile) -> bool:
    """Merge the managed patch into a *staged copy* of a schema custom file.

    Existing user keys are preserved.  Runtime code does not call this helper;
    candidate tooling owns the target directory and can safely discard it.
    """

    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - project dependency
        raise RuntimeError("应用 Rime 候选补丁需要 PyYAML") from exc

    try:
        current = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"无法读取 Rime 补丁文件：{path}") from exc
    if current is None:
        current = {}
    if not isinstance(current, dict):
        raise ValueError(f"Rime 补丁文件必须是映射：{path}")
    patch = current.setdefault("patch", {})
    if not isinstance(patch, dict):
        raise ValueError(f"Rime patch 节点必须是映射：{path}")

    changed = False
    for key, value in managed_patch(profile).items():
        if patch.get(key) != value:
            patch[key] = value
            changed = True
    if not changed:
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(current, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return True


__all__ = [
    "DEFAULT_GRAMMAR_LANGUAGE",
    "DEFAULT_GRAMMAR_MODEL",
    "DEFAULT_SCHEMA",
    "DEFAULT_USER_DATA_DIR",
    "LEGACY_USER_DATA_DIR",
    "RimeProfile",
    "apply_managed_patch",
    "managed_patch",
    "resolve_rime_profile",
    "resolve_shared_data_dir",
    "validate_grammar_model_name",
]
