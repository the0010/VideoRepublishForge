"""Local persistence for unpublished bilibili submission drafts.

A draft is the archive form's snapshot saved on purpose by the user, so it must
survive the process.  It is deliberately *not* stored in ``UserSettingsStore``:
``ui_settings.json`` holds reusable defaults, and
``BiliUploadPage.serialize_settings`` promises never to persist draft text there.
Drafts live under ``state/`` instead, next to the upload credential.

Framework-independent by design (no Qt import): the GUI owns the queue, this
module only owns the file.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

from core.atomic_replace import writable_replace_target
from media_sink.models import ArchiveMeta, SubtitleTrack, UploadSelection
from subforge_app import local_data_paths

logger = logging.getLogger(__name__)


#: Payload version.  A future incompatible shape bumps this and is skipped by
#: :meth:`BiliDraftStore.load` rather than being guessed at.
DRAFTS_VERSION = 1


@dataclass(frozen=True, slots=True)
class BiliDraft:
    """One saved-but-unpublished submission."""

    draft_id: str
    meta: ArchiveMeta
    selection: UploadSelection
    updated_at: float = 0.0


@dataclass(frozen=True, slots=True)
class DraftLoadResult:
    """What :meth:`BiliDraftStore.load_detailed` found on disk.

    ``degraded`` is the signal the upload page needs: an unreadable file is
    indistinguishable from an empty one at the ``load()`` return type, and that
    is exactly how a corrupt file used to get overwritten by the next save.
    """

    drafts: tuple[BiliDraft, ...] = ()
    degraded: bool = False
    #: Where the unusable bytes were moved, when they could be moved at all.
    backup_path: str = ""


def new_draft_id() -> str:
    return uuid.uuid4().hex


def draft_to_mapping(draft: BiliDraft) -> dict:
    """Render a draft as JSON-safe primitives.

    Every field of :class:`ArchiveMeta` and :class:`UploadSelection` is written,
    so a round trip cannot silently drop what the user typed.
    """
    meta = draft.meta
    selection = draft.selection
    return {
        "draft_id": draft.draft_id,
        "updated_at": float(draft.updated_at),
        "meta": {
            "title": meta.title,
            "tid": int(meta.tid),
            "tags": list(meta.tags),
            "copyright": int(meta.copyright),
            "source": meta.source,
            "desc": meta.desc,
            "dynamic": meta.dynamic,
            "cover_path": meta.cover_path,
            "dtime": meta.dtime,
            "open_subtitle": bool(meta.open_subtitle),
        },
        "selection": {
            "video_path": selection.video_path,
            "line": selection.line,
            "threads": selection.threads,
            "subtitles": [
                {"path": track.path, "lan": track.lan} for track in selection.subtitles
            ],
        },
    }


def draft_from_mapping(data: object) -> BiliDraft | None:
    """Rebuild a draft from user-visible runtime state.

    Every field is coerced here rather than at the read sites: a truncated or
    hand-edited file must never be able to raise out of the upload page's
    constructor.  A record without a usable ``draft_id`` is dropped -- the id is
    what lets 保存 overwrite the draft being edited instead of duplicating it.
    """
    if not isinstance(data, Mapping):
        return None
    draft_id = data.get("draft_id")
    if not isinstance(draft_id, str) or not draft_id:
        return None
    raw_meta = data.get("meta")
    raw_meta = raw_meta if isinstance(raw_meta, Mapping) else {}
    raw_selection = data.get("selection")
    raw_selection = raw_selection if isinstance(raw_selection, Mapping) else {}

    meta = ArchiveMeta(
        title=_text(raw_meta.get("title")),
        tid=_integer(raw_meta.get("tid"), 0),
        tags=tuple(_text(tag) for tag in _sequence(raw_meta.get("tags")) if _text(tag)),
        copyright=_integer(raw_meta.get("copyright"), 2),
        source=_text(raw_meta.get("source")),
        desc=_raw_text(raw_meta.get("desc")),
        dynamic=_raw_text(raw_meta.get("dynamic")),
        cover_path=_text(raw_meta.get("cover_path")),
        dtime=_optional_integer(raw_meta.get("dtime")),
        open_subtitle=bool(raw_meta.get("open_subtitle")),
    )
    subtitles = tuple(
        SubtitleTrack(path=_text(track.get("path")), lan=_text(track.get("lan")))
        for track in _sequence(raw_selection.get("subtitles"))
        if isinstance(track, Mapping) and _text(track.get("path"))
    )
    selection = UploadSelection(
        video_path=_text(raw_selection.get("video_path")),
        line=_optional_text(raw_selection.get("line")),
        threads=_optional_integer(raw_selection.get("threads")),
        subtitles=subtitles,
    )
    return BiliDraft(
        draft_id=draft_id,
        meta=meta,
        selection=selection,
        updated_at=_number(data.get("updated_at")),
    )


class BiliDraftStore:
    """Read and atomically rewrite the whole draft list.

    The list is small and always rewritten as a unit, which keeps the file
    consistent with the queue's draft rows without any merge logic.  Writes are
    best-effort: a read-only ``local_data/bili_upload/`` must not break submitting.
    """

    def __init__(self, path: Path | str | None = None) -> None:
        # Resolved through the module, not imported by value: the test harness
        # redirects local_data_paths at import time so nothing writes into the
        # developer's own local_data/ directory.
        self.path = (
            Path(path) if path is not None else Path(local_data_paths.BILI_DRAFTS_PATH)
        )
        self._lock = threading.RLock()

    @property
    def directory(self) -> Path:
        return self.path.parent

    def load(self) -> tuple[BiliDraft, ...]:
        return self.load_detailed().drafts

    def load_detailed(self) -> DraftLoadResult:
        """Load, reporting whether unusable bytes had to be set aside first.

        A file that exists but cannot be understood (truncated, hand-edited into
        invalid JSON, or written by a future ``version``) is *renamed* out of the
        way rather than silently read as empty: the next ``save_all`` rewrites
        the whole list, so an empty read would delete every other draft the user
        had.  Drafts hold hand-written 简介/动态 text, which is unrecoverable.
        """
        with self._lock:
            payload, degraded, backup = self._read_payload()
            if not degraded and payload and (
                _integer(payload.get("version"), 0) != DRAFTS_VERSION
            ):
                # A version we cannot read is just as unusable as broken JSON,
                # and just as much at risk of being overwritten by the next save.
                degraded = True
                backup = self._backup_unreadable("version")
                payload = {}
        if _integer(payload.get("version"), 0) != DRAFTS_VERSION:
            return DraftLoadResult((), degraded, backup)
        drafts: list[BiliDraft] = []
        seen: set[str] = set()
        for record in _sequence(payload.get("drafts")):
            draft = draft_from_mapping(record)
            if draft is None or draft.draft_id in seen:
                continue
            seen.add(draft.draft_id)
            drafts.append(draft)
        return DraftLoadResult(tuple(drafts), degraded, backup)

    def save_all(self, drafts: Iterable[BiliDraft]) -> bool:
        """Rewrite the file; ``False`` means nothing reached disk."""
        payload = {
            "version": DRAFTS_VERSION,
            "drafts": [draft_to_mapping(draft) for draft in drafts],
        }
        with self._lock:
            if self._overwrite_blocked():
                return False
            return self._write_payload(payload)

    def _overwrite_blocked(self) -> bool:
        """True when the current file is unreadable *and* was not moved aside.

        Every write here replaces the whole list, so it is only safe when the
        old bytes are either understood or preserved.  ``_read_payload``
        preserves them by renaming whenever it can, but an ``OSError`` on read
        is the one case it deliberately leaves alone —— on Windows that is
        almost always a sharing violation (another process, an indexer or an AV
        scanner holds the handle) or a permission problem, i.e. a file whose
        contents are perfectly intact.  Renaming it would usually fail anyway,
        and would be wrong if it succeeded.

        So this transient read failure must not turn into a silent
        ``os.replace`` over a complete file: refuse the save, let the caller
        tell the user, and let the next attempt succeed once the handle is
        released.  Corrupt-but-backed-up files do not block anything, since
        their bytes are already safe under ``*.corrupt-*.json``.
        """
        _payload, degraded, backup = self._read_payload()
        if degraded and not backup:
            logger.warning(
                "[drafts] 拒绝覆盖当前无法读取的草稿文件：%s", self.path.name
            )
            return True
        return False

    def upsert(self, draft: BiliDraft) -> bool:
        with self._lock:
            drafts = [item for item in self.load() if item.draft_id != draft.draft_id]
            drafts.append(draft)
            return self.save_all(drafts)

    def remove(self, draft_id: str) -> bool:
        with self._lock:
            drafts = [item for item in self.load() if item.draft_id != draft_id]
            return self.save_all(drafts)

    def _read_payload(self) -> tuple[dict, bool, str]:
        """Return ``(payload, degraded, backup_path)``.

        A missing file is the normal empty case and is *not* degraded; anything
        else that fails to parse is, and its bytes are preserved first.
        """
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}, False, ""
        except OSError:
            # Unreadable but present: do not touch it, and do not claim it is
            # empty either -- renaming a file we cannot even read risks losing
            # it for good.
            logger.warning("[drafts] 无法读取草稿文件 %s", self.path.name, exc_info=True)
            return {}, True, ""
        try:
            payload = json.loads(text)
        except ValueError:
            return {}, True, self._backup_unreadable("json")
        if not isinstance(payload, dict):
            return {}, True, self._backup_unreadable("shape")
        return payload, False, ""

    def _backup_unreadable(self, reason: str) -> str:
        """Move the unusable file aside so the next save cannot overwrite it."""
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        target = self.path.with_name(
            f"{self.path.stem}.corrupt-{stamp}{self.path.suffix}"
        )
        if target.exists():
            target = self.path.with_name(
                f"{self.path.stem}.corrupt-{stamp}-{uuid.uuid4().hex[:6]}{self.path.suffix}"
            )
        try:
            os.replace(self.path, target)
        except OSError:
            logger.warning(
                "[drafts] 草稿文件损坏（%s），且备份失败：%s", reason, self.path.name,
                exc_info=True,
            )
            return ""
        logger.warning(
            "[drafts] 草稿文件损坏（%s），原文件已备份为 %s", reason, target.name
        )
        return str(target)

    def _write_payload(self, payload: dict) -> bool:
        # 固定名的临时文件会被两个 writer 互相踩；进程号 + 随机后缀让每次写独占。
        temporary = self.path.with_suffix(
            f".json.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with open(temporary, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False))
                handle.flush()
                # 断电后留下一个截断的 JSON，等价于把用户的全部草稿删掉一次
                # （见 load_detailed）。fsync 把这个窗口收窄到重命名本身。
                os.fsync(handle.fileno())
            # Windows 上 os.replace 到带只读位的目标会抛 PermissionError；
            # user_settings 早就处理了这一情况，这里跟上（共用同一个 helper）。
            with writable_replace_target(self.path):
                os.replace(temporary, self.path)
        except OSError:
            # 草稿是便利功能，不是正确性依赖：只读的 state/ 目录不能让投稿页崩。
            # 但也不能一声不吭：调用方据返回值改状态栏文案。
            logger.warning("[drafts] 草稿写入失败：%s", self.path.name, exc_info=True)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        return True


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _raw_text(value: object) -> str:
    """Verbatim text: 简介/动态 keep the user typed layout, blank lines included."""
    return value if isinstance(value, str) else ""


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _sequence(value: object) -> tuple:
    return tuple(value) if isinstance(value, (list, tuple)) else ()


def _number(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _integer(value: object, fallback: int) -> int:
    if isinstance(value, bool):
        return fallback
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return fallback


def _optional_integer(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None


__all__ = [
    "BiliDraft",
    "BiliDraftStore",
    "DRAFTS_VERSION",
    "DraftLoadResult",
    "draft_from_mapping",
    "draft_to_mapping",
    "new_draft_id",
]
