from __future__ import annotations

import json
import threading

from app.latency_metrics import LatencyMetrics


def test_latency_metrics_are_bounded_and_numeric_only(tmp_path):
    path = tmp_path / "state/latency.json"
    metrics = LatencyMetrics(path, max_samples=2, runtime_version="2.4.0-test")
    metrics.record(
        "normal",
        capture_ms=3,
        prepare_ms=7,
        asr_wait_ms=11,
        asr_ms=120,
        delivery_ms=4,
        total_ms=140,
        outcome="submitted",
    )
    metrics.record(
        "long",
        capture_ms=4,
        prepare_ms=6,
        asr_wait_ms=9,
        asr_ms=130,
        slm_ms=500,
        delivery_ms=5,
        total_ms=650,
        outcome="submitted",
    )
    metrics.record(
        "normal",
        capture_ms=5,
        prepare_ms=8,
        asr_wait_ms=10,
        asr_ms=90,
        delivery_ms=3,
        total_ms=100,
        outcome="empty_asr",
    )
    assert metrics.flush() is True

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["samples"]) == 2
    assert payload["version"] == 4
    assert payload["runtime_version"] == "2.4.0-test"
    assert all("text" not in sample for sample in payload["samples"])
    assert metrics.summary()["count"] == 2
    assert metrics.summary()["modes"] == {"long": 1, "normal": 1}
    assert metrics.summary()["success_rate"] == 0.5
    assert metrics.summary()["latency_ms"]["prepare"]["max"] == 8
    assert metrics.summary()["latency_ms"]["asr_wait"]["max"] == 10
    assert metrics.summary()["latency_ms"]["delivery"]["max"] == 5
    assert metrics.summary()["by_mode"]["normal"]["count"] == 1


def test_latency_metrics_reload_and_clamp_invalid_values(tmp_path):
    path = tmp_path / "latency.json"
    metrics = LatencyMetrics(path, runtime_version="2.4.0-test")
    metrics.record("normal", asr_ms=-3, total_ms=9_999_999, outcome="success")
    metrics.flush()

    reloaded = LatencyMetrics(path, runtime_version="2.4.0-test")
    sample = reloaded.snapshot()[0]
    assert sample.asr_ms == 0.0
    assert sample.total_ms == 3_600_000.0
    assert reloaded.summary()["success_rate"] == 1.0


def test_latency_percentiles_use_nearest_rank(tmp_path):
    metrics = LatencyMetrics(
        tmp_path / "latency.json",
        max_samples=10,
        runtime_version="2.4.0-test",
    )
    for value in (1, 2, 3, 100):
        metrics.record("normal", total_ms=value, outcome="submitted")
    summary = metrics.summary()
    assert summary["latency_ms"]["total"]["p50"] == 2
    assert summary["latency_ms"]["total"]["p95"] == 100


def test_latency_metrics_never_mix_samples_from_another_runtime_version(tmp_path):
    path = tmp_path / "latency.json"
    previous = LatencyMetrics(path, runtime_version="2.3.7")
    previous.record("normal", total_ms=200, outcome="submitted")
    assert previous.flush() is True

    current = LatencyMetrics(path, runtime_version="2.4.0-rc.1")
    summary = current.summary()
    assert summary["count"] == 0
    assert summary["sample_scope"] == "version_mismatch"
    assert summary["runtime_version"] == "2.4.0-rc.1"
    assert summary["stored_runtime_version"] == "2.3.7"
    assert summary["ignored_sample_count"] == 1

    current.record("submit", total_ms=180, outcome="submitted")
    assert current.flush() is True
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["runtime_version"] == "2.4.0-rc.1"
    assert [sample["mode"] for sample in payload["samples"]] == ["submit"]


def test_latency_metrics_quarantine_unversioned_legacy_samples(tmp_path):
    path = tmp_path / "latency.json"
    path.write_text(
        json.dumps(
            {
                "version": 3,
                "samples": [
                    {
                        "mode": "normal",
                        "total_ms": 200,
                        "outcome": "submitted",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    metrics = LatencyMetrics(path, runtime_version="2.4.0-rc.1")
    summary = metrics.summary()
    assert summary["count"] == 0
    assert summary["sample_scope"] == "legacy_unversioned"
    assert summary["stored_runtime_version"] == ""
    assert summary["ignored_sample_count"] == 1


def test_first_current_version_records_are_not_lost_during_concurrent_migration(tmp_path):
    path = tmp_path / "latency.json"
    previous = LatencyMetrics(path, runtime_version="2.3.7")
    previous.record("normal", total_ms=100, outcome="submitted")
    assert previous.flush() is True

    current = LatencyMetrics(path, runtime_version="2.4.0-rc.1", max_samples=20)
    barrier = threading.Barrier(8)

    def record(index: int) -> None:
        barrier.wait()
        current.record("submit", total_ms=100 + index, outcome="submitted")

    threads = [threading.Thread(target=record, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    summary = current.summary()
    assert summary["sample_scope"] == "current"
    assert summary["ignored_sample_count"] == 0
    assert summary["count"] == 8
