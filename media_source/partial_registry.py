"""Track download sandboxes that were deliberately kept for a later resume.

yt-dlp's ``.part`` files *are* the resume, so a suspended -- or shutdown-
interrupted -- task must not have its sandbox deleted.  The price of that is
residue: nothing on disk distinguishes ``.subforge_temp/task_ab12`` as
"tomorrow's resume" from "a folder someone abandoned last month", and
``DownloadService`` only sweeps a temp root when a *new* download happens to
target the same output directory.  A user who downloads once, closes the app
mid-transfer and never returns to that folder keeps the partial forever.

This registry is the missing record.  It names every sandbox the app chose to
keep and when, so the next launch can reclaim whatever aged out, the user can
wipe the rest on demand, and a resumed task can drop its own entry.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable

from subforge_app.local_data_paths import online_video_state_dir


DEFAULT_MAX_AGE_SECONDS = 7 * 24 * 3600

# Every path this module deletes must look exactly like a download sandbox. The
# registry is a plain JSON file in a user-writable directory, and its whole job
# is to hand paths to rmtree -- a truncated or hand-edited entry must not be
# able to aim that at somebody's documents folder (or, for an empty string, at
# the working directory).
_SANDBOX_PREFIX = "task_"
_SANDBOX_ROOT_NAME = ".subforge_temp"


class PathProbeResult(Enum):
    """Whether a directory exists, is absent, or cannot currently be reached."""

    DIRECTORY = "directory"
    MISSING = "missing"
    UNREACHABLE = "unreachable"


def probe_directory(path: str | Path) -> PathProbeResult:
    """Probe a directory without treating an offline drive as a missing path."""
    path = Path(os.path.abspath(str(path)))
    try:
        return (
            PathProbeResult.DIRECTORY
            if stat.S_ISDIR(path.stat().st_mode)
            else PathProbeResult.MISSING
        )
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return PathProbeResult.UNREACHABLE

    anchor = Path(path.anchor)
    try:
        if anchor and stat.S_ISDIR(anchor.stat().st_mode):
            return PathProbeResult.MISSING
    except OSError:
        pass
    return PathProbeResult.UNREACHABLE


def _default_app_root() -> Path:
    return Path(__file__).resolve().parents[1]


def is_sandbox_path(task_dir: str | Path) -> bool:
    """Whether ``task_dir`` has the shape ``<output>/.subforge_temp/task_<key>``."""
    path = Path(str(task_dir))
    return (
        path.name.startswith(_SANDBOX_PREFIX)
        and len(path.name) > len(_SANDBOX_PREFIX)
        and path.parent.name == _SANDBOX_ROOT_NAME
    )


def newest_mtime(task_dir: str | Path) -> float:
    """Most recent activity anywhere inside a download sandbox.

    A resumed download appends to an existing ``.part`` without touching the
    directory's own mtime, so judging the directory alone would let a sweeper
    reclaim a sandbox that has been actively downloaded into for days.
    """
    task_dir = Path(task_dir)
    try:
        newest = task_dir.stat().st_mtime
    except OSError:
        return float("inf")
    for root, _dirs, files in os.walk(task_dir):
        for name in files:
            try:
                newest = max(newest, (Path(root) / name).stat().st_mtime)
            except OSError:
                continue
    return newest


@dataclass(frozen=True, slots=True)
class PartialEntry:
    """One preserved sandbox as the registry knows it, plus its live size."""

    task_dir: Path
    output_dir: str
    filename: str
    source_url: str
    title: str
    updated_at: float
    size_bytes: int

    @property
    def exists(self) -> bool:
        return self.task_dir.is_dir()


@dataclass(frozen=True, slots=True)
class SweepResult:
    removed_dirs: int = 0
    freed_bytes: int = 0
    pruned_records: int = 0


class PartialDownloadRegistry:
    """Persist which download sandboxes are worth keeping, and reclaim the rest."""

    _VERSION = 1

    def __init__(
        self,
        app_root: str | Path | None = None,
        *,
        path_probe: Callable[[Path], PathProbeResult] | None = None,
    ) -> None:
        root = Path(app_root) if app_root else _default_app_root()
        self.state_dir = online_video_state_dir(root)
        self.path = self.state_dir / "partials.json"
        self._path_probe = path_probe or probe_directory
        # 每个写操作都是 load → modify → save，而 _save 是整文件覆盖写：没有锁时
        # 两个重叠的写会互相丢记录（沙箱失去 title/source_url，从「上次未完成下载」
        # 里消失，退化成只能整体清理的孤儿）。可重入锁允许 discard() 内部再调 forget()。
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ reads

    def entries(self) -> tuple[PartialEntry, ...]:
        """Recorded sandboxes that still exist on disk, newest first."""
        records = [
            record
            for record in self._load()
            if self._probe(record["task_dir"]) is PathProbeResult.DIRECTORY
        ]
        entries = [
            PartialEntry(
                task_dir=Path(record["task_dir"]),
                output_dir=record.get("output_dir", ""),
                filename=record.get("filename", ""),
                source_url=record.get("source_url", ""),
                title=record.get("title", ""),
                updated_at=float(record.get("updated_at", 0.0)),
                size_bytes=self._directory_size(Path(record["task_dir"])),
            )
            for record in records
        ]
        return tuple(sorted(entries, key=lambda entry: entry.updated_at, reverse=True))

    def total_bytes(self) -> int:
        return sum(entry.size_bytes for entry in self.entries())

    # ----------------------------------------------------------------- writes

    def note_root(self, temp_root: str | Path) -> None:
        """Remember a sandbox root so the sweep can reach it later.

        Called when a download is queued, *before* any bytes exist. Records are
        only written once a sandbox does, so a process killed during its very
        first download into a folder would otherwise leave a sandbox in a
        directory the registry has never heard of -- reachable by nothing except
        the user happening to download there again.
        """
        resolved = self._normalize(temp_root)
        if resolved.name != _SANDBOX_ROOT_NAME:
            return
        with self._lock:
            roots = self._load_roots()
            if resolved in {self._normalize(root) for root in roots}:
                return
            self._save(self._load(), roots=[*roots, str(resolved)])

    def record(
        self,
        task_dir: str | Path,
        *,
        output_dir: str = "",
        filename: str = "",
        source_url: str = "",
        title: str = "",
        now: float | None = None,
    ) -> None:
        """Remember an existing sandbox; re-recording refreshes its age."""
        resolved = self._normalize(task_dir)
        if not is_sandbox_path(resolved):
            return
        probe = self._probe(resolved)
        if probe is PathProbeResult.MISSING:
            self.forget(resolved)
            return
        if probe is PathProbeResult.UNREACHABLE:
            return
        self._upsert(
            resolved,
            output_dir=output_dir,
            filename=filename,
            source_url=source_url,
            title=title,
            now=now,
        )

    def register_pending(
        self,
        task_dir: str | Path,
        *,
        output_dir: str = "",
        filename: str = "",
        source_url: str = "",
        title: str = "",
        now: float | None = None,
    ) -> None:
        """Persist task metadata before yt-dlp creates the sandbox.

        A task killed during its first transfer is then recoverable once its
        ``.part`` file is visible on the next launch. ``entries()`` omits an
        absent directory, and ``sweep()`` removes a pending record that never
        gained one.
        """
        resolved = self._normalize(task_dir)
        if not is_sandbox_path(resolved):
            return
        self._upsert(
            resolved,
            output_dir=output_dir,
            filename=filename,
            source_url=source_url,
            title=title,
            now=now,
        )

    def _upsert(
        self,
        resolved: Path,
        *,
        output_dir: str,
        filename: str,
        source_url: str,
        title: str,
        now: float | None,
    ) -> None:
        with self._lock:
            records = [
                record
                for record in self._load()
                if self._normalize(record["task_dir"]) != resolved
            ]
            records.append({
                "task_dir": str(resolved),
                "output_dir": str(output_dir),
                "filename": str(filename),
                "source_url": str(source_url),
                "title": str(title),
                "updated_at": float(now if now is not None else time.time()),
            })
            self._save(records)

    def forget(self, task_dir: str | Path) -> None:
        """Drop the record without touching the directory itself."""
        resolved = self._normalize(task_dir)
        with self._lock:
            records = self._load()
            kept = [
                record
                for record in records
                if self._normalize(record["task_dir"]) != resolved
            ]
            if len(kept) != len(records):
                self._save(kept)

    def discard(self, task_dir: str | Path) -> int:
        """Delete one sandbox and drop its record; returns the bytes freed.

        A directory that survives -- Windows keeps a handle on a ``.part`` for a
        moment after the writer dies -- keeps its record. Forgetting it anyway
        would report bytes as freed while turning them into residue nothing can
        find, which is the exact failure this registry exists to prevent.
        """
        resolved = self._normalize(task_dir)
        with self._lock:
            probe = self._probe(resolved)
            if probe is PathProbeResult.MISSING:
                self.forget(resolved)
                return 0
            if probe is PathProbeResult.UNREACHABLE:
                return 0
            freed = self._directory_size(resolved)
            if not self._remove_tree(resolved):
                return 0
            self.forget(resolved)
            return freed

    def discard_all(self) -> SweepResult:
        """Delete every recorded sandbox -- the user's explicit "clean up now"."""
        removed = 0
        freed = 0
        kept: list[dict] = []
        with self._lock:
            for record in self._load():
                task_dir = self._normalize(record["task_dir"])
                probe = self._probe(task_dir)
                if probe is PathProbeResult.UNREACHABLE:
                    kept.append(record)
                    continue
                if probe is PathProbeResult.MISSING:
                    continue
                size = self._directory_size(task_dir)
                if self._remove_tree(task_dir):
                    removed += 1
                    freed += size
                else:
                    kept.append(record)
            self._save(kept)
        return SweepResult(removed_dirs=removed, freed_bytes=freed)

    def sweep(
        self,
        max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
        *,
        extra_roots: Iterable[str | Path] = (),
    ) -> SweepResult:
        """Reclaim aged-out sandboxes and forget records whose directory is gone.

        Also sweeps *unrecorded* ``task_*`` directories sitting in the same temp
        roots: those are crash leftovers from a run that never got to write a
        record, and they are exactly the residue nothing else ever collects.
        Roots come from three places: the parent of every record, every folder
        ever handed to :meth:`note_root`, and ``extra_roots`` for a caller that
        knows about one the registry does not (the default download folder).
        """
        with self._lock:
            cutoff = time.time() - max_age_seconds
            kept: list[dict] = []
            removed = 0
            freed = 0
            pruned = 0
            temp_roots = self._sweepable_roots(extra_roots)
            for record in self._load():
                task_dir = self._normalize(record["task_dir"])
                probe = self._probe(task_dir)
                if probe is PathProbeResult.UNREACHABLE:
                    kept.append(record)
                    continue
                if probe is PathProbeResult.MISSING:
                    pruned += 1
                    continue
                # Bytes written after we recorded the sandbox mean somebody is still
                # using it -- another app instance resuming the same download -- so
                # the record's own age is not enough to condemn it.
                if (
                    float(record.get("updated_at", 0.0)) >= cutoff
                    or newest_mtime(task_dir) >= cutoff
                ):
                    kept.append(record)
                    continue
                size = self._directory_size(task_dir)
                if self._remove_tree(task_dir):
                    removed += 1
                    freed += size
                else:
                    kept.append(record)
            recorded = {self._normalize(record["task_dir"]) for record in kept}
            for temp_root in temp_roots:
                for orphan in self._orphan_dirs(temp_root, recorded, cutoff):
                    size = self._directory_size(orphan)
                    if self._remove_tree(orphan):
                        removed += 1
                        freed += size
            # A root whose sandbox folder is gone has nothing left to sweep; keeping
            # it would grow the file without bound across output directories.
            for temp_root in temp_roots:
                if self._probe(temp_root) is PathProbeResult.DIRECTORY:
                    self._prune_empty_root(temp_root)
            # Pruned *before* the save, so a root this very sweep emptied does not
            # get written back only to be dropped on the next launch.
            self._save(
                kept,
                roots=[
                    str(root)
                    for root in sorted(temp_roots)
                    if self._probe(root) is not PathProbeResult.MISSING
                ],
            )
        return SweepResult(removed_dirs=removed, freed_bytes=freed, pruned_records=pruned)

    def orphans(
        self,
        *,
        extra_roots: Iterable[str | Path] = (),
        protected: Iterable[str | Path] = (),
        min_idle_seconds: float = 300.0,
    ) -> tuple[Path, ...]:
        """Sandboxes on disk that no record names and nobody is writing to.

        A process killed before it could write a record leaves exactly this, and
        :meth:`entries` cannot see it -- so without this the residue label reads
        zero while gigabytes sit on disk. The idle grace is the only protection
        a *concurrent* instance's download has: an unrecorded sandbox carries no
        owner information at all.
        """
        cutoff = time.time() - min_idle_seconds
        recorded = {self._normalize(record["task_dir"]) for record in self._load()}
        recorded |= {self._normalize(path) for path in protected}
        found: list[Path] = []
        for temp_root in self._sweepable_roots(extra_roots):
            found.extend(self._orphan_dirs(temp_root, recorded, cutoff))
        return tuple(found)

    def orphan_bytes(self, **kwargs) -> tuple[int, int]:
        """``(count, bytes)`` of the sandboxes :meth:`orphans` would collect."""
        found = self.orphans(**kwargs)
        return len(found), sum(self._directory_size(path) for path in found)

    def discard_orphans(self, **kwargs) -> SweepResult:
        """Delete unrecorded sandboxes now, without waiting out the retention window."""
        removed = 0
        freed = 0
        roots: set[Path] = set()
        with self._lock:
            for orphan in self.orphans(**kwargs):
                roots.add(orphan.parent)
                size = self._directory_size(orphan)
                if self._remove_tree(orphan):
                    removed += 1
                    freed += size
            for temp_root in roots:
                self._prune_empty_root(temp_root)
        return SweepResult(removed_dirs=removed, freed_bytes=freed)

    def _sweepable_roots(self, extra_roots: Iterable[str | Path]) -> set[Path]:
        """Every temp root worth scanning, with the same shape guard as records.

        ``extra_roots`` comes from a caller, not from the state file, but it ends
        up feeding ``rmtree`` all the same -- so it gets validated too rather
        than being the one unchecked way in.
        """
        candidates = [
            *extra_roots,
            *self._load_roots(),
            *(Path(record["task_dir"]).parent for record in self._load()),
        ]
        return {
            self._normalize(root)
            for root in candidates
            if Path(str(root)).name == _SANDBOX_ROOT_NAME
        }

    # ------------------------------------------------------------- internals

    @staticmethod
    def _normalize(task_dir: str | Path) -> Path:
        return Path(os.path.abspath(str(task_dir)))

    def _probe(self, path: str | Path) -> PathProbeResult:
        return self._path_probe(self._normalize(path))

    @staticmethod
    def _directory_size(task_dir: Path) -> int:
        total = 0
        for root, _dirs, files in os.walk(task_dir):
            for name in files:
                try:
                    total += (Path(root) / name).stat().st_size
                except OSError:
                    continue
        return total

    def _remove_tree(self, task_dir: Path) -> bool:
        if self._probe(task_dir) is not PathProbeResult.DIRECTORY:
            return False
        shutil.rmtree(task_dir, ignore_errors=True)
        return self._probe(task_dir) is PathProbeResult.MISSING

    def _orphan_dirs(
        self,
        temp_root: Path, recorded: set[Path], cutoff: float
    ) -> list[Path]:
        if self._probe(temp_root) is not PathProbeResult.DIRECTORY:
            return []
        orphans = []
        try:
            children = list(temp_root.iterdir())
        except OSError:
            return []
        for entry in children:
            if not entry.is_dir() or not entry.name.startswith("task_"):
                continue
            if self._normalize(entry) in recorded:
                continue
            if newest_mtime(entry) >= cutoff:
                continue
            orphans.append(entry)
        return orphans

    @staticmethod
    def _prune_empty_root(temp_root: Path) -> None:
        try:
            temp_root.rmdir()
        except OSError:
            pass

    def _read_payload(self) -> dict:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _load_roots(self) -> list[str]:
        roots = self._read_payload().get("roots")
        if not isinstance(roots, list):
            return []
        return [
            root
            for root in roots
            if isinstance(root, str) and Path(root).name == _SANDBOX_ROOT_NAME
        ]

    def _load(self) -> list[dict]:
        entries = self._read_payload().get("entries")
        if not isinstance(entries, list):
            return []
        # Coerce here rather than at every read site: this file is user-visible
        # runtime state, and a hand-edited or truncated value must not be able
        # to raise out of the page constructor or out of closeEvent.
        sanitized: dict[Path, dict] = {}
        for record in entries:
            if not isinstance(record, dict) or not isinstance(record.get("task_dir"), str):
                continue
            if not is_sandbox_path(record["task_dir"]):
                continue
            record = dict(record)
            for key in ("output_dir", "filename", "source_url", "title"):
                value = record.get(key, "")
                record[key] = value if isinstance(value, str) else ""
            try:
                record["updated_at"] = float(record.get("updated_at", 0.0))
            except (TypeError, ValueError, OverflowError):
                record["updated_at"] = 0.0
            if not math.isfinite(record["updated_at"]):
                record["updated_at"] = 0.0
            task_dir = self._normalize(record["task_dir"])
            previous = sanitized.get(task_dir)
            if previous is None or record["updated_at"] >= previous["updated_at"]:
                sanitized[task_dir] = record
        return list(sanitized.values())

    def _save(self, records: list[dict], roots: list[str] | None = None) -> None:
        payload = {
            "version": self._VERSION,
            "entries": records,
            "roots": self._load_roots() if roots is None else roots,
        }
        # 固定名的临时文件会被两个 writer 互相踩；进程号 + 随机后缀让每次写独占。
        temporary = self.path.with_suffix(
            f".json.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
        except OSError:
            # The registry is a convenience, never a correctness dependency: a
            # read-only state dir must not break downloading.
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
