"""Versioned JSONL protocol shared by speech workers and their callers."""

from __future__ import annotations

import json
from pathlib import PurePosixPath, PureWindowsPath
from collections.abc import Mapping
from typing import Any


SCHEMA_VERSION = 1
MAX_PROTOCOL_LINE_BYTES = 1024 * 1024
EVENT_TYPES = frozenset(
    {"started", "stage", "progress", "warning", "result", "error", "cancelled"}
)


class SpeechProtocolError(ValueError):
    """Raised when a worker emits a malformed or unrelated event stream."""


def encode_event(event: Mapping[str, Any]) -> str:
    """Serialize one event as a bounded UTF-8 JSONL record."""

    try:
        line = json.dumps(
            dict(event), ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
    except (TypeError, ValueError) as error:
        raise SpeechProtocolError("event is not valid JSON") from error
    if len(line.encode("utf-8")) > MAX_PROTOCOL_LINE_BYTES:
        raise SpeechProtocolError("event exceeds the protocol line limit")
    return line + "\n"


class SpeechEventReader:
    """Incrementally parse and validate events for exactly one speech job."""

    def __init__(self, job_id: str) -> None:
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("job_id must be a non-empty string")
        self.job_id = job_id
        self._buffer = ""
        self._last_seq = 0
        self._finished = False
        self._terminal = False

    @property
    def last_seq(self) -> int:
        return self._last_seq

    def feed(self, text: str) -> list[dict[str, Any]]:
        """Accept a text chunk and return all complete, validated events."""

        if self._finished:
            raise SpeechProtocolError("event stream is already finished")
        if not isinstance(text, str):
            raise TypeError("protocol input must be text")
        self._buffer += text
        events: list[dict[str, Any]] = []
        while True:
            newline = self._buffer.find("\n")
            if newline < 0:
                self._check_line_size(self._buffer)
                break
            line = self._buffer[:newline]
            self._buffer = self._buffer[newline + 1 :]
            if line.endswith("\r"):
                line = line[:-1]
            self._check_line_size(line)
            if not line:
                raise SpeechProtocolError("blank protocol lines are not allowed")
            events.append(self._parse_line(line))
        return events

    def finish(self) -> None:
        """Mark EOF and reject a partial final record."""

        if self._finished:
            return
        if self._buffer:
            raise SpeechProtocolError("truncated protocol record at EOF")
        if not self._terminal:
            raise SpeechProtocolError("event stream ended without a terminal event")
        self._finished = True

    @staticmethod
    def _check_line_size(line: str) -> None:
        if len(line.encode("utf-8")) > MAX_PROTOCOL_LINE_BYTES:
            raise SpeechProtocolError("event exceeds the protocol line limit")

    def _parse_line(self, line: str) -> dict[str, Any]:
        if self._terminal:
            raise SpeechProtocolError("event received after the terminal event")
        try:
            value = json.loads(line)
        except json.JSONDecodeError as error:
            raise SpeechProtocolError("malformed JSON protocol record") from error
        if not isinstance(value, dict):
            raise SpeechProtocolError("protocol record must be a JSON object")
        if type(value.get("schema_version")) is not int or value["schema_version"] != SCHEMA_VERSION:
            raise SpeechProtocolError("unsupported speech protocol schema version")
        if value.get("job_id") != self.job_id:
            raise SpeechProtocolError("protocol record belongs to another job")
        sequence = value.get("seq")
        if type(sequence) is not int or sequence <= self._last_seq:
            raise SpeechProtocolError("protocol sequence numbers must rise strictly")
        event_type = value.get("type")
        if not isinstance(event_type, str) or event_type not in EVENT_TYPES:
            raise SpeechProtocolError("unknown speech protocol event type")
        self._validate_payload(event_type, value)
        self._last_seq = sequence
        if event_type in {"result", "error", "cancelled"}:
            self._terminal = True
        return value

    @staticmethod
    def _validate_payload(event_type: str, event: dict[str, Any]) -> None:
        if event_type == "stage":
            if not isinstance(event.get("stage"), str) or not event["stage"]:
                raise SpeechProtocolError("stage event requires a stage name")
        elif event_type == "progress":
            if not isinstance(event.get("stage"), str) or not event["stage"]:
                raise SpeechProtocolError("progress event requires a stage name")
            current = event.get("current")
            total = event.get("total")
            if type(current) is not int or current < 0:
                raise SpeechProtocolError("progress current must be a non-negative integer")
            if total is not None and (type(total) is not int or total < 0 or current > total):
                raise SpeechProtocolError("progress total is invalid")
            if "sample_rate" in event:
                rate = event["sample_rate"]
                if type(rate) is not int or rate <= 0 or total is None:
                    raise SpeechProtocolError("sample progress requires a positive rate and total")
                for key in ("start_sample", "end_sample"):
                    if key in event and (type(event[key]) is not int or not 0 <= event[key] <= total):
                        raise SpeechProtocolError("sample progress range is invalid")
                if event.get("start_sample", 0) > event.get("end_sample", total):
                    raise SpeechProtocolError("sample progress range is reversed")
            for key in ("segments_done", "segments_total"):
                if key in event and (type(event[key]) is not int or event[key] < 0):
                    raise SpeechProtocolError("segment progress is invalid")
        elif event_type == "warning":
            if not isinstance(event.get("message"), str):
                raise SpeechProtocolError("warning event requires a message")
        elif event_type == "result":
            outputs = event.get("outputs")
            if not isinstance(outputs, list) or not outputs or any(
                not isinstance(path, str) or not path for path in outputs
            ):
                raise SpeechProtocolError("result outputs must be a list of committed paths")
            if len(set(outputs)) != len(outputs):
                raise SpeechProtocolError("result outputs must not contain duplicate paths")
            for path in outputs:
                if not (PureWindowsPath(path).is_absolute() or PurePosixPath(path).is_absolute()):
                    raise SpeechProtocolError("result output paths must be absolute")
        elif event_type == "error":
            if not isinstance(event.get("code"), str) or not event["code"]:
                raise SpeechProtocolError("error event requires an error code")
            if not isinstance(event.get("message"), str) or not event["message"]:
                raise SpeechProtocolError("error event requires a message")
