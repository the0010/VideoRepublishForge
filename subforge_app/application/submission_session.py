"""WinUI-private store for the per-video submission work session (P01).

The Qt page keeps its own, much richer session in ``video_submission_session.json``. The WinUI host
never reads or writes that file: its entries (title/description follow state, source fields, tags, cover,
subtitles, the stored LLM candidate and the entry that was open) live in
``local_data_paths.WINUI_SUBMISSION_SESSION_PATH``. The file holds the user's unpublished text and local
paths only - never a cookie, a token or a QR link.

Like the Qt store, an unreadable or future-version primary file is left untouched and blocks automatic
writes, so an empty in-memory session cannot destroy data this build cannot decode.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.atomic_replace import writable_replace_target
from subforge_app import local_data_paths

SESSION_VERSION = 1
MAX_FILE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class SessionLoad:
    status: str  # "missing" | "loaded" | "recovered_backup" | "unreadable"
    entries: list[dict[str, Any]] = field(default_factory=list)
    active_entry_id: str | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status in {"missing", "loaded", "recovered_backup"}


class SubmissionSessionStore:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else Path(local_data_paths.WINUI_SUBMISSION_SESSION_PATH)
        self.backup_path = self.path.with_name(self.path.name + ".bak")
        self.write_blocked = False
        self.block_reason = ""

    # ---- reading ----------------------------------------------------------------------------
    @staticmethod
    def _decode(raw: bytes) -> tuple[dict[str, Any] | None, str]:
        if len(raw) > MAX_FILE_BYTES:
            return None, "file_too_large"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            return None, f"invalid_json: {error}"
        if not isinstance(data, dict):
            return None, "invalid_document"
        version = data.get("version")
        if isinstance(version, bool) or not isinstance(version, int):
            return None, f"unsupported_version: {version!r}"
        if version > SESSION_VERSION:
            return None, f"future_version: {version}"
        if version != SESSION_VERSION or not isinstance(data.get("entries"), list):
            return None, "invalid_document"
        return data, ""

    def load(self) -> SessionLoad:
        if not self.path.exists():
            return SessionLoad("missing")
        try:
            raw = self.path.read_bytes()
        except OSError as error:
            self._block(str(error) or "unreadable")
            return SessionLoad("unreadable", detail=self.block_reason)
        primary, issue = self._decode(raw)
        if primary is not None:
            return SessionLoad("loaded", [e for e in primary["entries"] if isinstance(e, dict)],
                               primary.get("active_entry_id") if isinstance(primary.get("active_entry_id"), str) else None)
        self._block(issue)
        try:
            backup_raw = self.backup_path.read_bytes()
        except OSError:
            backup_raw = b""
        backup, _ = self._decode(backup_raw) if backup_raw else (None, "")
        if backup is not None:
            return SessionLoad("recovered_backup", [e for e in backup["entries"] if isinstance(e, dict)],
                               backup.get("active_entry_id") if isinstance(backup.get("active_entry_id"), str) else None,
                               issue)
        return SessionLoad("unreadable", detail=issue)

    def _block(self, reason: str) -> None:
        self.write_blocked = True
        self.block_reason = reason or "unreadable"

    # ---- writing ----------------------------------------------------------------------------
    def save(self, entries: list[dict[str, Any]], active_entry_id: str | None) -> tuple[bool, str]:
        if self.write_blocked:
            return False, self.block_reason
        payload = {"version": SESSION_VERSION, "active_entry_id": active_entry_id, "entries": entries}
        try:
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                                 allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as error:
            return False, str(error)
        if len(encoded) > MAX_FILE_BYTES:
            return False, "session_too_large"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists():
                try:
                    previous = self.path.read_bytes()
                except OSError as error:
                    return False, str(error)
                if self._decode(previous)[0] is None:
                    self._block("primary file became unreadable")
                    return False, self.block_reason
                self._atomic_write(self.backup_path, previous)
            self._atomic_write(self.path, encoded)
            return True, ""
        except OSError as error:
            return False, str(error)

    @staticmethod
    def _atomic_write(target: Path, data: bytes) -> None:
        descriptor, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        temporary = Path(temp_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            with writable_replace_target(target):
                os.replace(temporary, target)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


__all__ = ["SESSION_VERSION", "SessionLoad", "SubmissionSessionStore"]
