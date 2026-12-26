"""Atomic persistence for the user's online-video download task list.

This file stores task descriptions supplied by the queue, not yt-dlp state.
The queue serializer deliberately omits media and subtitle URLs, raw extractor
metadata, and credentials so a restart always refreshes temporary stream URLs
before a task can resume.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any



class DownloadTaskStore:
    """Read and atomically replace the persisted task records."""

    VERSION = 1

    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            from subforge_app.local_data_paths import ONLINE_VIDEO_TASKS_PATH

            path = ONLINE_VIDEO_TASKS_PATH
        self.path = Path(path)
        self.notice = ""
        self._write_blocked = False

    @property
    def write_blocked(self) -> bool:
        return self._write_blocked

    def load(self) -> tuple[dict[str, Any], ...]:
        if not self.path.exists():
            return ()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            self._preserve_unreadable_file("格式损坏")
            return ()
        if not isinstance(payload, dict) or payload.get("version") != self.VERSION:
            self._preserve_unreadable_file("版本不受支持")
            return ()
        records = payload.get("tasks")
        if not isinstance(records, list) or any(not isinstance(item, Mapping) for item in records):
            self._preserve_unreadable_file("任务列表结构无效")
            return ()
        return tuple(dict(item) for item in records)

    def _preserve_unreadable_file(self, reason: str) -> None:
        backup = self.path.with_name(
            f"{self.path.stem}.recovery-{int(time.time())}-{uuid.uuid4().hex[:8]}{self.path.suffix}"
        )
        try:
            os.replace(self.path, backup)
        except OSError:
            self._write_blocked = True
            self.notice = f"下载任务记录{reason}，原文件无法旁置，已停止写入以保留恢复机会。"
            return
        self.notice = f"下载任务记录{reason}，已保留恢复副本：{backup.name}。"

    def save(self, records: Sequence[Mapping[str, Any]]) -> None:
        """Publish one complete snapshot; a crash leaves either version intact."""
        if self._write_blocked:
            raise OSError("Unreadable task records could not be preserved; writes are blocked.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        payload = {
            "version": self.VERSION,
            "tasks": [dict(record) for record in records],
        }
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)
