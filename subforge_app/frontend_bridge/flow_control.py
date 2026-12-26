"""Bounded outbound events: progress can coalesce, terminal events cannot vanish."""

from __future__ import annotations

import copy
import time
from collections import OrderedDict, defaultdict, deque
from threading import Lock
from collections.abc import Callable
from typing import Any

from .protocol import ProtocolError, encode_message, make_message


class EventOutbox:
    """Producers never wait on pipe I/O; the transport drains this queue.

    Capacity exhaustion of critical events is an explicit fatal connection
    condition. The owner must stop accepting work and clean up, rather than
    retrying a side effect or dropping its result. Progress is non-authoritative.
    """

    def __init__(self, session_id: str, *, capacity: int = 256, critical_reserve: int = 32, max_streams: int = 4096, progress_interval: float = 0.1, clock: Callable[[], float] = time.monotonic):
        if type(capacity) is not int or type(critical_reserve) is not int or not 1 <= critical_reserve <= capacity:
            raise ValueError("invalid queue capacity")
        if type(max_streams) is not int or max_streams < 1 or not 0 <= progress_interval <= 60:
            raise ValueError("invalid event limits")
        make_message("hello", session_id, payload={})
        self.session_id = session_id
        self.capacity = capacity
        self.critical_reserve = critical_reserve
        self.max_streams = max_streams
        self.progress_interval = progress_interval
        self._clock = clock
        self._critical: deque[dict[str, Any]] = deque()
        self._progress: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        self._sequence: defaultdict[str, int] = defaultdict(int)
        self._last_progress: dict[str, float] = {}
        self._closed_streams: set[str] = set()
        self._lock = Lock()
        self.failed = False

    def __len__(self) -> int:
        with self._lock:
            return len(self._critical) + len(self._progress)

    def publish(self, event: str, stream_id: str, payload: dict[str, Any], *, critical: bool = True, terminal: bool = False, **identities: Any) -> bool:
        candidate = make_message("event", self.session_id, event=event, stream_id=stream_id, sequence=1, payload=copy.deepcopy(payload), **identities)
        encode_message(candidate)
        key = (stream_id, event)
        with self._lock:
            if self.failed:
                raise ProtocolError("connection_failed", "事件通道已停止，请关闭本次会话。")
            if stream_id in self._closed_streams:
                if critical:
                    raise ProtocolError("stream_closed", "终态事件流已经关闭。")
                return False
            if stream_id not in self._sequence:
                if len(self._sequence) >= self.max_streams:
                    self.failed = True
                    raise ProtocolError("event_overflow", "事件流数量超过限制，通信必须停止。")
                self._sequence[stream_id] = 0
            if terminal and not critical:
                raise ValueError("terminal events must be critical")
            if critical:
                # Invalidate earlier replaceable state for this stream: it must
                # not arrive after a terminal/error/decision state.
                for old_key in [item for item in self._progress if item[0] == stream_id]:
                    del self._progress[old_key]
                if len(self._critical) + len(self._progress) >= self.capacity:
                    if self._progress:
                        self._progress.popitem(last=False)
                    else:
                        self.failed = True
                        raise ProtocolError("event_overflow", "关键事件队列已满，通信必须停止。")
                self._critical.append(candidate)
                if terminal:
                    self._closed_streams.add(stream_id)
                return True
            if key in self._progress:
                self._progress[key] = candidate
                return True
            if len(self._progress) >= self.capacity - self.critical_reserve or len(self._critical) + len(self._progress) >= self.capacity:
                return False
            self._progress[key] = candidate
            return True

    def pop(self) -> dict[str, Any] | None:
        with self._lock:
            if self._critical:
                message = self._critical.popleft()
            elif self._progress:
                now = self._clock()
                ready_key = next((key for key in self._progress if now - self._last_progress.get(key[0], -float("inf")) >= self.progress_interval), None)
                if ready_key is None:
                    return None
                message = self._progress.pop(ready_key)
                self._last_progress[message["stream_id"]] = now
            else:
                return None
            stream_id = message["stream_id"]
            self._sequence[stream_id] += 1
            message["sequence"] = self._sequence[stream_id]
            return message
