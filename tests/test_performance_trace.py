from __future__ import annotations

import json
import queue
import threading
from pathlib import Path

import pytest

from subforge_app import performance_trace as trace


def _prepare_trace(monkeypatch, *, capacity: int = 8192) -> None:
    """Reset module state after any prior writer has had its bounded shutdown."""
    monkeypatch.setattr(trace, "TRACE_ENABLED", True)
    prior_writer = trace._writer_thread
    if prior_writer is not None and prior_writer.is_alive():
        trace.shutdown(timeout=1.0)
        prior_writer.join(1.0)
    monkeypatch.setattr(trace, "_state_lock", threading.Lock())
    monkeypatch.setattr(trace, "_event_queue", None)
    monkeypatch.setattr(trace, "_writer_thread", None)
    monkeypatch.setattr(trace, "_closed", False)
    monkeypatch.setattr(trace, "_writer_failed", False)
    monkeypatch.setattr(trace, "_dropped_events", 0)
    monkeypatch.setattr(trace, "_heartbeat_timer", None)
    monkeypatch.setattr(trace, "_QUEUE_CAPACITY", capacity)


def test_disabled_tracing_creates_no_writer_file_or_timer(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(trace, "TRACE_ENABLED", False)
    monkeypatch.setattr(trace, "PERF_TRACE_PATH", tmp_path / "trace.jsonl")
    monkeypatch.setattr(trace, "_event_queue", None)
    monkeypatch.setattr(trace, "_writer_thread", None)
    monkeypatch.setattr(trace, "_heartbeat_timer", None)

    @trace.traced("test.disabled")
    def operation(value: str) -> str:
        return value

    with trace.span("test.disabled_span"):
        assert operation("unchanged") == "unchanged"
    trace.mark("test.disabled_mark")
    trace.count("test.disabled_count", 4)
    trace.start_gui_heartbeat(object())
    trace.shutdown()

    assert not trace.enabled()
    assert trace._writer_thread is None
    assert trace._event_queue is None
    assert trace._heartbeat_timer is None
    assert not trace.PERF_TRACE_PATH.exists()


def test_bounded_queue_counts_dropped_events(monkeypatch) -> None:
    _prepare_trace(monkeypatch, capacity=1)
    monkeypatch.setattr(trace, "_event_queue", queue.Queue(maxsize=1))
    # A non-started placeholder keeps _emit from creating a real writer here.
    monkeypatch.setattr(trace, "_writer_thread", object())

    trace.mark("test.first")
    trace.mark("test.second")

    assert trace._event_queue.qsize() == 1
    assert trace._dropped_events == 1


@pytest.mark.serial
def test_trace_records_scalar_events_without_callable_inputs(monkeypatch, tmp_path: Path) -> None:
    _prepare_trace(monkeypatch)
    monkeypatch.setattr(trace, "PERF_TRACE_PATH", tmp_path / "trace.jsonl")
    secret_input = "business input that must never appear in the trace"

    @trace.traced("test.decorated")
    def operation(value: str) -> str:
        return value

    assert operation(secret_input) == secret_input
    with trace.span("test.scope"):
        trace.mark("test.point")
        trace.count("test.items", 3)

    trace.shutdown(timeout=1.0)
    trace.shutdown(timeout=1.0)

    content = trace.PERF_TRACE_PATH.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in content.splitlines()]
    assert secret_input not in content
    assert {row["name"] for row in rows} >= {
        "test.decorated",
        "test.scope",
        "test.point",
        "test.items",
    }
    assert all(isinstance(row["ts_ns"], int) for row in rows)
    assert all(set(row) <= {"kind", "name", "ts_ns", "duration_ns", "value"} for row in rows)
    assert next(row for row in rows if row["name"] == "test.items")["value"] == 3
    assert isinstance(next(row for row in rows if row["name"] == "test.scope")["duration_ns"], int)


@pytest.mark.serial
def test_trace_write_failure_does_not_escape_gui_calls(monkeypatch, tmp_path: Path) -> None:
    _prepare_trace(monkeypatch)
    monkeypatch.setattr(trace, "PERF_TRACE_PATH", tmp_path / "trace.jsonl")

    def fail_open(*_args, **_kwargs):
        raise OSError("trace path is unavailable")

    monkeypatch.setattr(Path, "open", fail_open)

    trace.mark("test.write_failure")
    trace.shutdown(timeout=1.0)
    trace.shutdown(timeout=1.0)

    assert trace._writer_failed
    assert not trace.PERF_TRACE_PATH.exists()
