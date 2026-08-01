"""Privacy-preserving rolling latency metrics for the voice pipeline.

Only numeric timings, mode names and outcome labels are retained.  Spoken or
committed text is never written to this file.  The metrics are deliberately
best-effort: a slow or unavailable state file must never delay text input.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, asdict
import json
import math
import os
from pathlib import Path
import statistics
import threading
import time
import tempfile
from typing import Any

try:
    from vocotype_version import __version__ as _VOCOTYPE_VERSION
except (ImportError, AttributeError):
    _VOCOTYPE_VERSION = "unknown"


DEFAULT_LATENCY_PATH = "~/.local/state/vocotype/latency.json"
MAX_SAMPLES = 100


@dataclass(frozen=True)
class LatencySample:
    mode: str
    capture_ms: float
    prepare_ms: float
    asr_wait_ms: float
    asr_ms: float
    slm_ms: float
    delivery_ms: float
    total_ms: float
    outcome: str


def _number(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(number, 3_600_000.0))


class LatencyMetrics:
    """Thread-safe bounded samples with asynchronous best-effort persistence."""

    def __init__(
        self,
        path: str | os.PathLike[str] = DEFAULT_LATENCY_PATH,
        *,
        max_samples: int = MAX_SAMPLES,
        runtime_version: str | None = None,
    ) -> None:
        self.path = Path(os.path.expanduser(str(path))).resolve()
        self.max_samples = max(1, min(int(max_samples), MAX_SAMPLES))
        self.runtime_version = str(runtime_version or _VOCOTYPE_VERSION or "unknown")[:64]
        self._stored_runtime_version = self.runtime_version
        self._ignored_sample_count = 0
        self._sample_scope = "current"
        self._samples: deque[LatencySample] = deque(maxlen=self.max_samples)
        self._lock = threading.Lock()
        self._flush_running = False
        self._flush_again = False
        self._load()

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return
        values = payload.get("samples", []) if isinstance(payload, dict) else []
        if not isinstance(values, list):
            return
        stored_version = str(payload.get("runtime_version", "") or "")[:64]
        self._stored_runtime_version = stored_version
        if not stored_version:
            self._ignored_sample_count = len(values)
            self._sample_scope = "legacy_unversioned"
            return
        if stored_version != self.runtime_version:
            self._ignored_sample_count = len(values)
            self._sample_scope = "version_mismatch"
            return
        for value in values[-self.max_samples :]:
            if not isinstance(value, dict):
                continue
            self._samples.append(
                LatencySample(
                    mode=str(value.get("mode", "normal"))[:24] or "normal",
                    capture_ms=_number(value.get("capture_ms")),
                    prepare_ms=_number(value.get("prepare_ms")),
                    asr_wait_ms=_number(value.get("asr_wait_ms")),
                    asr_ms=_number(value.get("asr_ms")),
                    slm_ms=_number(value.get("slm_ms")),
                    delivery_ms=_number(value.get("delivery_ms")),
                    total_ms=_number(value.get("total_ms")),
                    outcome=str(value.get("outcome", "unknown"))[:32] or "unknown",
                )
            )

    def record(
        self,
        mode: str,
        *,
        capture_ms: float = 0.0,
        prepare_ms: float = 0.0,
        asr_wait_ms: float = 0.0,
        asr_ms: float = 0.0,
        slm_ms: float = 0.0,
        delivery_ms: float = 0.0,
        total_ms: float = 0.0,
        outcome: str = "unknown",
    ) -> None:
        sample = LatencySample(
            mode=str(mode or "normal")[:24] or "normal",
            capture_ms=_number(capture_ms),
            prepare_ms=_number(prepare_ms),
            asr_wait_ms=_number(asr_wait_ms),
            asr_ms=_number(asr_ms),
            slm_ms=_number(slm_ms),
            delivery_ms=_number(delivery_ms),
            total_ms=_number(total_ms),
            outcome=str(outcome or "unknown")[:32] or "unknown",
        )
        with self._lock:
            if self._sample_scope != "current":
                self._samples.clear()
                self._stored_runtime_version = self.runtime_version
                self._ignored_sample_count = 0
                self._sample_scope = "current"
            self._samples.append(sample)
            if self._flush_running:
                self._flush_again = True
                return
            self._flush_running = True
            self._flush_again = False
        threading.Thread(
            target=self._flush_worker,
            name="vocotype-latency-flush",
            daemon=True,
        ).start()

    def _flush_worker(self) -> None:
        while True:
            self.flush()
            with self._lock:
                if not self._flush_again:
                    self._flush_running = False
                    return
                self._flush_again = False

    def flush(self) -> bool:
        with self._lock:
            values = [asdict(sample) for sample in self._samples]
        payload = {
            "version": 4,
            "runtime_version": self.runtime_version,
            "updated_at": time.time(),
            "samples": values,
        }
        temporary: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(self.path.parent, 0o700)
            except OSError:
                pass
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            temporary = None
            return True
        except OSError:
            return False
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def snapshot(self) -> tuple[LatencySample, ...]:
        with self._lock:
            return tuple(self._samples)

    def summary(self) -> dict[str, Any]:
        samples = self.snapshot()
        scope = {
            "runtime_version": self.runtime_version,
            "stored_runtime_version": self._stored_runtime_version,
            "sample_scope": self._sample_scope,
            "ignored_sample_count": self._ignored_sample_count,
        }
        if not samples:
            return {
                **scope,
                "count": 0,
                "success_rate": 0.0,
                "modes": {},
                "outcomes": {},
                "by_mode": {},
                "latency_ms": {},
            }

        def stats(values: list[float]) -> dict[str, float]:
            ordered = sorted(values)
            percentile = lambda ratio: ordered[
                min(len(ordered) - 1, max(0, math.ceil(len(ordered) * ratio) - 1))
            ]
            return {
                "avg": round(statistics.mean(values), 2),
                "p50": round(percentile(0.50), 2),
                "p95": round(percentile(0.95), 2),
                "max": round(max(values), 2),
            }

        success_outcomes = {"submitted", "completed", "success"}
        modes: dict[str, int] = {}
        outcomes: dict[str, int] = {}
        for sample in samples:
            modes[sample.mode] = modes.get(sample.mode, 0) + 1
            outcomes[sample.outcome] = outcomes.get(sample.outcome, 0) + 1

        def latency(samples_for_mode: tuple[LatencySample, ...] | list[LatencySample]):
            return {
                "capture": stats([sample.capture_ms for sample in samples_for_mode]),
                "prepare": stats([sample.prepare_ms for sample in samples_for_mode]),
                "asr_wait": stats([sample.asr_wait_ms for sample in samples_for_mode]),
                "asr": stats([sample.asr_ms for sample in samples_for_mode]),
                "slm": stats([sample.slm_ms for sample in samples_for_mode]),
                "delivery": stats(
                    [sample.delivery_ms for sample in samples_for_mode]
                ),
                "total": stats([sample.total_ms for sample in samples_for_mode]),
            }

        by_mode: dict[str, Any] = {}
        for mode in sorted(modes):
            mode_samples = [sample for sample in samples if sample.mode == mode]
            by_mode[mode] = {
                "count": len(mode_samples),
                "success_rate": round(
                    sum(sample.outcome in success_outcomes for sample in mode_samples)
                    / len(mode_samples),
                    4,
                ),
                "latency_ms": latency(mode_samples),
            }
        return {
            **scope,
            "count": len(samples),
            "success_rate": round(
                sum(sample.outcome in success_outcomes for sample in samples)
                / len(samples),
                4,
            ),
            "modes": modes,
            "outcomes": outcomes,
            "by_mode": by_mode,
            "latency_ms": latency(samples),
        }


def load_latency_summary(path: str | os.PathLike[str] = DEFAULT_LATENCY_PATH) -> dict[str, Any]:
    """Read persisted numeric metrics without starting the input method."""
    return LatencyMetrics(path).summary()


__all__ = [
    "DEFAULT_LATENCY_PATH",
    "LatencyMetrics",
    "LatencySample",
    "load_latency_summary",
]
