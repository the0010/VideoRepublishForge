"""Opt-in, scalar-only performance tracing for startup and GUI hot paths.

Tracing is inert unless ``LINGUAFORGE_PERF=1`` is present before import. When
enabled, the first event starts one bounded, serial writer thread; the GUI only
adds small scalar records to its queue.
"""

from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from subforge_app.local_data_paths import PERF_TRACE_PATH


TRACE_ENABLED = os.environ.get("LINGUAFORGE_PERF") == "1"
_QUEUE_CAPACITY = 8192
_BATCH_SIZE = 128
_STAGE_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,96}\Z")
_STOP = object()
_F = TypeVar("_F", bound=Callable[..., Any])

_state_lock = threading.Lock()
_event_queue: queue.Queue[object] | None = None
_writer_thread: threading.Thread | None = None
_closed = False
_writer_failed = False
_dropped_events = 0
_heartbeat_timer = None


def enabled() -> bool:
    """Return the import-time tracing switch."""
    return TRACE_ENABLED


def _safe_stage_name(name: object) -> str:
    # Event names are deliberately limited to short phase labels. Invalid names
    # become a constant rather than exposing arbitrary caller-supplied text.
    if isinstance(name, str) and _STAGE_NAME_RE.fullmatch(name):
        return name
    return "trace.invalid_stage"


def _is_closing() -> bool:
    with _state_lock:
        return _closed or _writer_failed


def _writer_main(event_queue: queue.Queue[object]) -> None:
    """Drain event batches and own the trace file for its entire lifetime."""
    global _closed, _writer_failed

    try:
        PERF_TRACE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with PERF_TRACE_PATH.open("a", encoding="utf-8", newline="\n") as stream:
            while True:
                try:
                    first = event_queue.get(timeout=0.05)
                except queue.Empty:
                    if _is_closing():
                        break
                    continue

                if first is _STOP:
                    break

                batch = [first]
                stop_after_batch = False
                while len(batch) < _BATCH_SIZE:
                    try:
                        item = event_queue.get_nowait()
                    except queue.Empty:
                        break
                    if item is _STOP:
                        stop_after_batch = True
                        break
                    batch.append(item)

                for event in batch:
                    stream.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
                    stream.write("\n")
                stream.flush()
                if stop_after_batch:
                    break

            with _state_lock:
                dropped = _dropped_events
            if dropped:
                summary = {
                    "kind": "count",
                    "name": "trace.dropped",
                    "ts_ns": time.perf_counter_ns(),
                    "value": int(dropped),
                }
                stream.write(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
                stream.write("\n")
                stream.flush()
    except Exception:
        # Diagnostics must never escape into a GUI callback or startup path.
        with _state_lock:
            _writer_failed = True
            _closed = True


def _ensure_writer_locked() -> queue.Queue[object] | None:
    global _event_queue, _writer_thread, _closed, _writer_failed

    if _closed or _writer_failed:
        return None
    if _event_queue is None:
        try:
            _event_queue = queue.Queue(maxsize=max(1, int(_QUEUE_CAPACITY)))
        except Exception:
            _closed = True
            return None
    if _writer_thread is None:
        try:
            _writer_thread = threading.Thread(
                target=_writer_main,
                args=(_event_queue,),
                name="LinguaForgePerformanceTrace",
                daemon=True,
            )
            _writer_thread.start()
        except Exception:
            _writer_failed = True
            _closed = True
            return None
    return _event_queue


def _emit(kind: str, name: object, *, duration_ns: int | None = None, value: int | None = None) -> None:
    global _dropped_events

    if not TRACE_ENABLED:
        return
    event: dict[str, object] = {
        "kind": kind,
        "name": _safe_stage_name(name),
        "ts_ns": time.perf_counter_ns(),
    }
    if duration_ns is not None:
        event["duration_ns"] = max(0, int(duration_ns))
    if value is not None:
        event["value"] = int(value)

    with _state_lock:
        event_queue = _ensure_writer_locked()
        if event_queue is None:
            return
        try:
            event_queue.put_nowait(event)
        except queue.Full:
            _dropped_events += 1


@contextmanager
def span(name: str) -> Iterator[None]:
    """Record the elapsed time of a fixed-name phase without recording inputs."""
    if not TRACE_ENABLED:
        yield
        return
    started_ns = time.perf_counter_ns()
    try:
        yield
    finally:
        _emit("span", name, duration_ns=time.perf_counter_ns() - started_ns)


def traced(name: str) -> Callable[[_F], _F]:
    """Decorate a callable with a named span; arguments and results are ignored."""

    def decorate(function: _F) -> _F:
        @wraps(function)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if not TRACE_ENABLED:
                return function(*args, **kwargs)
            with span(name):
                return function(*args, **kwargs)

        return wrapped  # type: ignore[return-value]

    return decorate


def mark(name: str) -> None:
    """Record a point-in-time phase marker."""
    _emit("mark", name)


def count(name: str, value: int = 1) -> None:
    """Record an integer counter for a fixed-name phase."""
    if isinstance(value, bool) or not isinstance(value, int):
        value = 0
    _emit("count", name, value=value)


def start_gui_heartbeat(parent: object) -> None:
    """Start a 20 ms GUI-thread timer that records actual callback intervals."""
    global _heartbeat_timer

    if not TRACE_ENABLED:
        return
    with _state_lock:
        if _closed or _heartbeat_timer is not None:
            return
    try:
        from PyQt5.QtCore import QTimer

        timer = QTimer(parent)
        timer.setInterval(20)
        last_tick_ns = time.perf_counter_ns()

        def record_heartbeat() -> None:
            nonlocal last_tick_ns
            now_ns = time.perf_counter_ns()
            interval_ns = max(0, now_ns - last_tick_ns)
            last_tick_ns = now_ns
            _emit("mark", "gui.heartbeat", duration_ns=interval_ns)

        timer.timeout.connect(record_heartbeat)
        with _state_lock:
            if _closed:
                timer.stop()
                return
            if _heartbeat_timer is None:
                _heartbeat_timer = timer
                timer.start()
            else:
                timer.stop()
    except Exception:
        # A missing Qt timer must not turn diagnostics into a startup failure.
        return


def shutdown(timeout: float = 1.0) -> None:
    """Stop the GUI timer and ask the writer to drain within a finite wait."""
    global _closed, _heartbeat_timer

    if not TRACE_ENABLED:
        return
    try:
        timeout_seconds = max(0.0, float(timeout))
    except (TypeError, ValueError, OverflowError):
        timeout_seconds = 1.0
    deadline = time.monotonic() + timeout_seconds

    with _state_lock:
        timer = _heartbeat_timer
        _heartbeat_timer = None
    if timer is not None:
        try:
            timer.stop()
        except Exception:
            pass

    with _state_lock:
        _closed = True
        event_queue = _event_queue
        writer = _writer_thread
        if event_queue is not None and writer is not None and writer.is_alive():
            try:
                event_queue.put(_STOP, timeout=max(0.0, deadline - time.monotonic()))
            except Exception:
                # The writer also observes _closed after draining if the queue
                # remained full for the whole budget.
                pass

    if writer is not None and writer is not threading.current_thread():
        try:
            writer.join(max(0.0, deadline - time.monotonic()))
        except Exception:
            pass
