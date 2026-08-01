"""Permission-checked secret storage for VoCoType credentials."""

from __future__ import annotations

import json
import logging
import os
import stat
import tempfile
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)

DEFAULT_SECRET_PATH = "~/.config/vocotype/secrets.json"
SLM_API_KEY_NAME = "slm_api_key"
MAX_SECRET_FILE_BYTES = 64 * 1024


def normalize_secret_path(path: str | None = None) -> Path:
    return Path(os.path.expanduser(str(path or DEFAULT_SECRET_PATH))).resolve()


def secret_file_security_issue(path: str | Path) -> str:
    """Return a reason when a secret file is unsafe, otherwise an empty string."""

    candidate = Path(path)
    try:
        info = candidate.stat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"

    if not stat.S_ISREG(info.st_mode):
        return "not_regular_file"
    if hasattr(os, "getuid") and int(info.st_uid) != int(os.getuid()):
        return "wrong_owner"
    if stat.S_IMODE(info.st_mode) & 0o077:
        return "permissions_too_open"
    if info.st_size > MAX_SECRET_FILE_BYTES:
        return "file_too_large"
    return ""


def load_private_json(path: str | Path) -> dict[str, Any]:
    candidate = normalize_secret_path(str(path))
    issue = secret_file_security_issue(candidate)
    if issue:
        if issue != "missing":
            logger.warning("拒绝读取不安全的密钥文件(%s): %s", candidate, issue)
        return {}
    try:
        with candidate.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        logger.warning("读取密钥文件失败(%s): %s", candidate, exc)
        return {}
    return payload if isinstance(payload, dict) else {}


def read_secret(path: str | Path, name: str) -> str:
    value = load_private_json(path).get(str(name or ""), "")
    return str(value or "").strip()


def write_private_json(path: str | Path, payload: dict[str, Any]) -> Path:
    """Atomically write a small JSON document with owner-only permissions."""

    if not isinstance(payload, dict):
        raise TypeError("private JSON payload must be an object")
    candidate = normalize_secret_path(str(path))
    candidate.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(candidate.parent, 0o700)
    except OSError:
        pass

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=candidate.parent,
            prefix=f".{candidate.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, candidate)
        temp_path = None
        return candidate
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def write_secret(path: str | Path, name: str, value: str) -> Path:
    candidate = normalize_secret_path(str(path))
    current = load_private_json(candidate) if candidate.exists() else {}
    updated = dict(current)
    updated[str(name)] = str(value)
    return write_private_json(candidate, updated)
