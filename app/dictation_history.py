"""Recent committed voice dictations with optional private persistence."""

from __future__ import annotations

from contextlib import contextmanager
from collections import deque
from dataclasses import dataclass
import fcntl
import json
import math
import os
from pathlib import Path
import queue
import re
import stat
import tempfile
import threading
import time
from typing import Iterator, Optional
import uuid


DEFAULT_HISTORY_PATH = "~/.local/state/vocotype/dictation-history.json"
HISTORY_SCHEMA_VERSION = 2
MAX_HISTORY_ENTRIES = 1000
MAX_HISTORY_FILE_BYTES = 16 * 1024 * 1024
MAX_HISTORY_TEXT_CHARS = 100_000
MAX_DELETION_MARKERS = 4096
HISTORY_MODES = {"normal", "long", "submit", "ask", "translate", "unknown"}


class HistoryStorageError(RuntimeError):
    """A bounded error that does not include private paths or history text."""

    def __init__(self, code: str):
        self.code = str(code or "storage_error")
        super().__init__(self.code)


@dataclass(frozen=True)
class HistoryEntry:
    entry_id: str
    text: str
    created_at: float
    mode: str = "unknown"

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.entry_id,
            "text": self.text,
            "created_at": self.created_at,
            "mode": self.mode,
        }


@dataclass(frozen=True)
class HistoryReadResult:
    entries: tuple[HistoryEntry, ...]
    exists: bool
    error: str = ""


@dataclass(frozen=True)
class _HistoryDocument:
    entries: tuple[HistoryEntry, ...]
    deleted_ids: tuple[str, ...]
    clear_before: float


def _bounded_limit(value: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        parsed = 100
    return max(1, min(MAX_HISTORY_ENTRIES, parsed))


def _history_path(path: str) -> Path:
    # Do not resolve symlinks: all reads and mutations reject a symlink target.
    raw = str(path or DEFAULT_HISTORY_PATH)
    if not raw.strip() or len(raw) > 4096 or "\x00" in raw:
        raise HistoryStorageError("invalid_path")
    try:
        return Path(os.path.expanduser(raw)).absolute()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HistoryStorageError("invalid_path") from exc


def _normalize_mode(value: object) -> str:
    mode = str(value or "unknown").strip().lower()
    return mode if mode in HISTORY_MODES else "unknown"


def _safe_timestamp(value: object) -> float:
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(timestamp) or timestamp < 0:
        return 0.0
    return timestamp


def _legacy_entry_id(index: int, text: str) -> str:
    # Position is stable for an unchanged v1 snapshot and does not retain a
    # text-derived hash after deletion.
    return f"legacy-{max(0, int(index)):04d}"


def _valid_entry_id(value: object) -> str:
    entry_id = str(value or "").strip()
    return entry_id if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", entry_id) else ""


def _inspect_existing_target(target: Path) -> os.stat_result | None:
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HistoryStorageError("unreadable") from exc
    if stat.S_ISLNK(info.st_mode):
        raise HistoryStorageError("symlink")
    if not stat.S_ISREG(info.st_mode):
        raise HistoryStorageError("not_regular_file")
    if hasattr(os, "getuid") and int(info.st_uid) != int(os.getuid()):
        raise HistoryStorageError("wrong_owner")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise HistoryStorageError("permissions_too_open")
    if int(info.st_size) > MAX_HISTORY_FILE_BYTES:
        raise HistoryStorageError("file_too_large")
    return info


def _parse_entry(raw: object, index: int) -> HistoryEntry | None:
    if isinstance(raw, str):
        if not raw:
            return None
        if len(raw) > MAX_HISTORY_TEXT_CHARS:
            raise HistoryStorageError("entry_too_large")
        return HistoryEntry(_legacy_entry_id(index, raw), raw, 0.0, "unknown")
    if not isinstance(raw, dict):
        return None
    text = raw.get("text")
    if not isinstance(text, str) or not text:
        return None
    if len(text) > MAX_HISTORY_TEXT_CHARS:
        raise HistoryStorageError("entry_too_large")
    entry_id = _valid_entry_id(raw.get("id"))
    if not entry_id:
        entry_id = _legacy_entry_id(index, text)
    return HistoryEntry(
        entry_id=entry_id,
        text=text,
        created_at=_safe_timestamp(raw.get("created_at")),
        mode=_normalize_mode(raw.get("mode")),
    )


def _read_document(target: Path) -> _HistoryDocument:
    info = _inspect_existing_target(target)
    if info is None:
        return _HistoryDocument((), (), 0.0)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise HistoryStorageError("invalid_json") from exc
    except OSError as exc:
        raise HistoryStorageError("unreadable") from exc
    if not isinstance(payload, dict):
        raise HistoryStorageError("invalid_schema")
    version = payload.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version not in {1, 2}:
        raise HistoryStorageError("invalid_schema")
    raw_items = payload.get("items", [])
    if not isinstance(raw_items, list):
        raise HistoryStorageError("invalid_schema")

    deleted_values = payload.get("deleted_ids", [])
    deleted_ids: tuple[str, ...] = ()
    if isinstance(deleted_values, list):
        deleted_ids = tuple(
            dict.fromkeys(
                entry_id
                for value in deleted_values[-MAX_DELETION_MARKERS:]
                if (entry_id := _valid_entry_id(value))
            )
        )
    deleted = set(deleted_ids)
    clear_before = _safe_timestamp(payload.get("clear_before"))
    entries: list[HistoryEntry] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_items[-MAX_HISTORY_ENTRIES:]):
        entry = _parse_entry(raw, index)
        if entry is None or entry.entry_id in seen:
            continue
        seen.add(entry.entry_id)
        if entry.entry_id in deleted:
            continue
        if clear_before and entry.created_at <= clear_before:
            continue
        entries.append(entry)
    return _HistoryDocument(tuple(entries), deleted_ids, clear_before)


def inspect_persisted_history(
    path: str = DEFAULT_HISTORY_PATH,
    max_entries: int = 100,
) -> HistoryReadResult:
    exists = False
    try:
        target = _history_path(path)
        exists = target.exists() or target.is_symlink()
        document = _read_document(target)
    except HistoryStorageError as exc:
        return HistoryReadResult((), exists, exc.code)
    except (OSError, ValueError):
        return HistoryReadResult((), exists, "unreadable")
    limit = _bounded_limit(max_entries)
    return HistoryReadResult(document.entries[-limit:], exists, "")


def load_persisted_history_entries(
    path: str = DEFAULT_HISTORY_PATH,
    max_entries: int = 100,
) -> tuple[HistoryEntry, ...]:
    return inspect_persisted_history(path, max_entries).entries


def load_persisted_history(
    path: str = DEFAULT_HISTORY_PATH,
    max_entries: int = 100,
) -> tuple[str, ...]:
    """Compatibility API returning only text for voice-edit repeat commands."""
    return tuple(
        entry.text for entry in load_persisted_history_entries(path, max_entries)
    )


def _ensure_parent(target: Path) -> None:
    try:
        parent_existed = target.parent.exists()
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise HistoryStorageError("parent_unwritable") from exc
    # Never chmod an existing custom directory such as ~/Documents. Only a
    # directory created for this history write is ours to tighten.
    if not parent_existed:
        try:
            target.parent.chmod(0o700)
        except OSError:
            pass


@contextmanager
def _exclusive_history_lock(target: Path) -> Iterator[None]:
    _ensure_parent(target)
    lock_path = target.with_name(f".{target.name}.lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise HistoryStorageError("lock_unavailable") from exc
    locked = False
    try:
        try:
            info = os.fstat(descriptor)
            if hasattr(os, "getuid") and int(info.st_uid) != int(os.getuid()):
                raise HistoryStorageError("lock_wrong_owner")
            os.fchmod(descriptor, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            locked = True
        except HistoryStorageError:
            raise
        except OSError as exc:
            raise HistoryStorageError("lock_unavailable") from exc
        yield
    finally:
        try:
            if locked:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(descriptor)


def _serialize_document(
    entries: tuple[HistoryEntry, ...],
    deleted_ids: tuple[str, ...],
    clear_before: float,
) -> dict[str, object]:
    return {
        "version": HISTORY_SCHEMA_VERSION,
        "items": [entry.to_dict() for entry in entries],
        "deleted_ids": list(deleted_ids[-MAX_DELETION_MARKERS:]),
        "clear_before": max(0.0, float(clear_before)),
    }


def _fit_entries_to_file_limit(
    entries: tuple[HistoryEntry, ...],
    deleted_ids: tuple[str, ...],
    clear_before: float,
) -> tuple[HistoryEntry, ...]:
    empty_payload = _serialize_document((), deleted_ids, clear_before)
    base_size = len(
        json.dumps(empty_payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )
    remaining = max(0, MAX_HISTORY_FILE_BYTES - base_size - 2)
    selected: list[HistoryEntry] = []
    for entry in reversed(entries):
        item_size = len(
            json.dumps(
                entry.to_dict(),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ) + 1
        if item_size > remaining:
            break
        selected.append(entry)
        remaining -= item_size
    return tuple(reversed(selected))


def _atomic_write_document(
    target: Path,
    entries: tuple[HistoryEntry, ...],
    deleted_ids: tuple[str, ...],
    clear_before: float,
) -> None:
    _inspect_existing_target(target)
    entries = _fit_entries_to_file_limit(entries, deleted_ids, clear_before)
    temporary: Optional[Path] = None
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
            json.dump(
                _serialize_document(entries, deleted_ids, clear_before),
                stream,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        temporary = None
        try:
            directory_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except HistoryStorageError:
        raise
    except OSError as exc:
        raise HistoryStorageError("write_failed") from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def delete_persisted_history_entry(
    entry_id: str,
    path: str = DEFAULT_HISTORY_PATH,
) -> bool:
    target = _history_path(path)
    _inspect_existing_target(target)
    with _exclusive_history_lock(target):
        document = _read_document(target)
        wanted = str(entry_id or "")
        if not wanted or not any(entry.entry_id == wanted for entry in document.entries):
            return False
        entries = tuple(entry for entry in document.entries if entry.entry_id != wanted)
        deleted = tuple(dict.fromkeys((*document.deleted_ids, wanted)))
        _atomic_write_document(target, entries, deleted, document.clear_before)
        return True


def restore_persisted_history_entry(
    entry: HistoryEntry,
    path: str = DEFAULT_HISTORY_PATH,
    max_entries: int = 100,
) -> bool:
    if (
        not isinstance(entry, HistoryEntry)
        or not entry.text
        or len(entry.text) > MAX_HISTORY_TEXT_CHARS
        or not _valid_entry_id(entry.entry_id)
    ):
        return False
    target = _history_path(path)
    _inspect_existing_target(target)
    with _exclusive_history_lock(target):
        document = _read_document(target)
        if any(item.entry_id == entry.entry_id for item in document.entries):
            return False
        if document.clear_before and entry.created_at <= document.clear_before:
            return False
        deleted = tuple(value for value in document.deleted_ids if value != entry.entry_id)
        entries = (*document.entries, entry)
        _atomic_write_document(
            target,
            tuple(entries[-_bounded_limit(max_entries) :]),
            deleted,
            document.clear_before,
        )
        return True


def clear_persisted_history(path: str = DEFAULT_HISTORY_PATH) -> None:
    target = _history_path(path)
    info = _inspect_existing_target(target)
    if info is None:
        return
    with _exclusive_history_lock(target):
        document = _read_document(target)
        deleted = tuple(
            dict.fromkeys(
                (*document.deleted_ids, *(entry.entry_id for entry in document.entries))
            )
        )[-MAX_DELETION_MARKERS:]
        clear_before = max(document.clear_before, time.time())
        _atomic_write_document(target, (), deleted, clear_before)


def repair_persisted_history_permissions(
    path: str = DEFAULT_HISTORY_PATH,
) -> bool:
    """Tighten an owner-controlled regular history file to mode 0600."""
    target = _history_path(path)
    try:
        info = target.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise HistoryStorageError("unreadable") from exc
    if stat.S_ISLNK(info.st_mode):
        raise HistoryStorageError("symlink")
    if not stat.S_ISREG(info.st_mode):
        raise HistoryStorageError("not_regular_file")
    if hasattr(os, "getuid") and int(info.st_uid) != int(os.getuid()):
        raise HistoryStorageError("wrong_owner")
    try:
        os.chmod(target, 0o600, follow_symlinks=False)
    except OSError as exc:
        raise HistoryStorageError("permission_repair_failed") from exc
    verified = target.lstat()
    if not stat.S_ISREG(verified.st_mode) or stat.S_IMODE(verified.st_mode) != 0o600:
        raise HistoryStorageError("permission_repair_failed")
    return True


class DictationHistory:
    """Keep recent voice results in memory, optionally persisted privately.

    Persistence is opt-in. Writes happen on a daemon worker so committing text
    never waits for disk I/O. Cross-process deletion markers prevent a running
    engine from reintroducing a row deleted in the settings history center.
    """

    def __init__(
        self,
        max_entries: int = 5,
        persist_path: Optional[str] = None,
    ):
        self.max_entries = _bounded_limit(max_entries)
        self.persist_path = str(persist_path or "").strip()
        inspected = (
            inspect_persisted_history(self.persist_path, self.max_entries)
            if self.persist_path
            else HistoryReadResult((), False, "")
        )
        self._items: deque[HistoryEntry] = deque(
            inspected.entries,
            maxlen=self.max_entries,
        )
        self._lock = threading.Lock()
        self._write_queue: "queue.Queue[tuple[HistoryEntry, ...] | None]" = queue.Queue(
            maxsize=1
        )
        self._writer: Optional[threading.Thread] = None
        self._last_persist_error = inspected.error
        if self.persist_path:
            self._writer = threading.Thread(
                target=self._writer_main,
                name="vocotype-history-writer",
                daemon=True,
            )
            self._writer.start()

    def remember(
        self,
        text: str,
        mode: str = "unknown",
        *,
        created_at: float | None = None,
    ) -> bool:
        value = str(text or "")
        if not value:
            return False
        if len(value) > MAX_HISTORY_TEXT_CHARS:
            value = value[:MAX_HISTORY_TEXT_CHARS]
        with self._lock:
            if self._items and self._items[-1].text == value:
                return False
            entry = HistoryEntry(
                entry_id=uuid.uuid4().hex,
                text=value,
                created_at=_safe_timestamp(
                    time.time() if created_at is None else created_at
                ),
                mode=_normalize_mode(mode),
            )
            self._items.append(entry)
            snapshot = tuple(self._items)
        self._queue_persist(snapshot)
        return True

    def latest(self) -> str:
        with self._lock:
            return self._items[-1].text if self._items else ""

    def snapshot(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(entry.text for entry in self._items)

    def entries_snapshot(self) -> tuple[HistoryEntry, ...]:
        with self._lock:
            return tuple(self._items)

    def persistence_error(self) -> str:
        with self._lock:
            return self._last_persist_error

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
        if self.persist_path:
            try:
                clear_persisted_history(self.persist_path)
            except HistoryStorageError as exc:
                with self._lock:
                    self._last_persist_error = exc.code
            else:
                with self._lock:
                    self._last_persist_error = ""

    def flush(self, timeout: float = 1.0) -> bool:
        """Wait briefly until the latest queued snapshot reaches disk."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if self._write_queue.unfinished_tasks == 0:
                return not bool(self.persistence_error())
            time.sleep(0.005)
        return self._write_queue.unfinished_tasks == 0 and not bool(
            self.persistence_error()
        )

    def _queue_persist(self, snapshot: tuple[HistoryEntry, ...]) -> None:
        if not self.persist_path:
            return
        try:
            self._write_queue.put_nowait(snapshot)
            return
        except queue.Full:
            pass
        try:
            self._write_queue.get_nowait()
            self._write_queue.task_done()
        except queue.Empty:
            pass
        try:
            self._write_queue.put_nowait(snapshot)
        except queue.Full:
            pass

    def _writer_main(self) -> None:
        while True:
            snapshot = self._write_queue.get()
            try:
                if snapshot is None:
                    return
                try:
                    self._write_snapshot(snapshot)
                except HistoryStorageError as exc:
                    with self._lock:
                        self._last_persist_error = exc.code
                except Exception:
                    # A background persistence bug must never terminate input
                    # or expose exception text that could contain a path.
                    with self._lock:
                        self._last_persist_error = "unexpected_error"
                else:
                    with self._lock:
                        self._last_persist_error = ""
            finally:
                self._write_queue.task_done()

    def _write_snapshot(self, snapshot: tuple[HistoryEntry, ...]) -> None:
        target = _history_path(self.persist_path)
        _inspect_existing_target(target)
        with _exclusive_history_lock(target):
            document = _read_document(target)
            deleted = set(document.deleted_ids)
            merged: dict[str, HistoryEntry] = {
                entry.entry_id: entry for entry in document.entries
            }
            for entry in snapshot:
                if entry.entry_id in deleted:
                    continue
                if document.clear_before and entry.created_at <= document.clear_before:
                    continue
                merged[entry.entry_id] = entry
            entries = tuple(merged.values())[-self.max_entries :]
            _atomic_write_document(
                target,
                entries,
                document.deleted_ids,
                document.clear_before,
            )


__all__ = [
    "DEFAULT_HISTORY_PATH",
    "DictationHistory",
    "HISTORY_SCHEMA_VERSION",
    "HistoryEntry",
    "HistoryReadResult",
    "HistoryStorageError",
    "clear_persisted_history",
    "delete_persisted_history_entry",
    "inspect_persisted_history",
    "load_persisted_history",
    "load_persisted_history_entries",
    "repair_persisted_history_permissions",
    "restore_persisted_history_entry",
]
