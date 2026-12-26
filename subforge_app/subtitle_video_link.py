"""Strict, local subtitle-to-video discovery."""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from subforge_app.file_matching import VIDEO_SUFFIXES


_LANGUAGES_2 = frozenset(
    "aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce ch co cr cs cu cv cy da de dv dz ee el en eo es et eu fa ff fi fj fo fr fy ga gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is it iu ja jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv mg mh mi mk ml mn mr ms mt my na nb nd ne ng nl nn no nr nv ny oc oj om or os pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg si sk sl sm sn so sq sr ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw ty ug uk ur uz ve vi vo wa wo xh yi yo za zh zu".split()
)
_LANGUAGES_3 = frozenset(
    "ara ben bul cat ces chi zho cze dan deu ger ell gre eng epo est fas per fin fra fre gle guj heb hin hrv hun ind ita jpn jav kan kor lat lav lit mal mar mkd mac msa may mya bur nep nld dut nor pan pol por ron rum rus slk slo spa srp swe tam tel tha tur ukr urd vie cym wel yue cmn nan hak hsn wuu".split()
)
_LANGUAGE_SUFFIX = re.compile(
    r"^(?P<stem>.+)\.(?P<language>[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?)$"
)
_REPARSE_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _key(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


def strip_valid_language_suffix(stem: str) -> str | None:
    """Remove one recognized terminal language tag, if it is valid."""
    match = _LANGUAGE_SUFFIX.fullmatch(stem)
    if match is None:
        return None
    language = match.group("language").split("-", 1)[0].casefold()
    if not (language in _LANGUAGES_2 if len(language) == 2 else language in _LANGUAGES_3):
        return None
    return match.group("stem")


@dataclass(frozen=True, slots=True)
class SubtitleVideoCandidate:
    path: str
    relative_path: str
    depth: int
    priority: int


@dataclass(frozen=True, slots=True)
class SubtitleVideoMatchResult:
    state: str
    search_root: str
    candidates: tuple[SubtitleVideoCandidate, ...] = ()
    scan_complete: bool = True
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SubtitleVideoRootIndex:
    """One root traversal shared by every subtitle in a batch."""

    search_root: str
    videos: tuple[SubtitleVideoCandidate, ...]
    scan_complete: bool = True
    cancelled: bool = False
    errors: tuple[str, ...] = ()
    recursive: bool = False


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _reparse(path: Path) -> tuple[bool, os.stat_result | None]:
    try:
        info = path.lstat()
    except OSError:
        return True, None
    return (
        stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_ATTRIBUTE),
        info,
    )


def _collect_direct(
    root: Path,
    cancel_event: Event | None,
) -> tuple[list[SubtitleVideoCandidate], list[Path], bool, bool, list[str]]:
    videos: list[SubtitleVideoCandidate] = []
    children: list[Path] = []
    errors: list[str] = []
    complete = True
    if cancel_event is not None and cancel_event.is_set():
        return videos, children, False, True, errors
    try:
        with os.scandir(root) as iterator:
            entries = sorted(iterator, key=lambda item: _key(item.name))
    except OSError as error:
        return videos, children, False, False, [str(error)]
    for entry in entries:
        if cancel_event is not None and cancel_event.is_set():
            return videos, children, False, True, errors
        child = Path(entry.path)
        try:
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & _REPARSE_ATTRIBUTE
            ):
                continue
            if stat.S_ISDIR(info.st_mode):
                try:
                    resolved = child.resolve(strict=True)
                except OSError as error:
                    complete = False
                    errors.append(str(error))
                    continue
                if _inside(resolved, root):
                    children.append(child)
                continue
            if not stat.S_ISREG(info.st_mode) or child.suffix.casefold() not in VIDEO_SUFFIXES:
                continue
            real_file = child.resolve(strict=True)
            if _inside(real_file, root):
                videos.append(
                    SubtitleVideoCandidate(
                        str(real_file), str(real_file.relative_to(root)), 0, 0
                    )
                )
        except OSError as error:
            complete = False
            errors.append(str(error))
    children.sort(key=lambda item: _key(item.name))
    return videos, children, complete, False, errors


def _collect_descendants(
    root: Path,
    direct_videos: list[SubtitleVideoCandidate],
    children: list[Path],
    *,
    initial_complete: bool,
    initial_errors: list[str],
    cancel_event: Event | None,
) -> SubtitleVideoRootIndex:
    videos = {os.path.normcase(item.path): item for item in direct_videos}
    errors = list(initial_errors)
    complete = initial_complete
    queue = deque((child, 1) for child in children)
    visited = {os.path.normcase(str(root))}
    while queue:
        if cancel_event is not None and cancel_event.is_set():
            ordered = tuple(sorted(videos.values(), key=lambda item: _key(item.relative_path)))
            return SubtitleVideoRootIndex(str(root), ordered, False, True, tuple(errors), True)
        directory, depth = queue.popleft()
        is_reparse, _info = _reparse(directory)
        if is_reparse:
            continue
        try:
            current = directory.resolve(strict=True)
        except OSError as error:
            complete = False
            errors.append(str(error))
            continue
        if not _inside(current, root):
            continue
        key = os.path.normcase(str(current))
        if key in visited:
            complete = False
            errors.append(f"directory cycle: {directory}")
            continue
        visited.add(key)
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda item: _key(item.name))
        except OSError as error:
            complete = False
            errors.append(str(error))
            continue
        for entry in entries:
            if cancel_event is not None and cancel_event.is_set():
                ordered = tuple(sorted(videos.values(), key=lambda item: _key(item.relative_path)))
                return SubtitleVideoRootIndex(str(root), ordered, False, True, tuple(errors), True)
            child = Path(entry.path)
            try:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or bool(
                    getattr(info, "st_file_attributes", 0) & _REPARSE_ATTRIBUTE
                ):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    try:
                        resolved = child.resolve(strict=True)
                    except OSError as error:
                        complete = False
                        errors.append(str(error))
                        continue
                    if _inside(resolved, root):
                        queue.append((child, depth + 1))
                    continue
                if not stat.S_ISREG(info.st_mode) or child.suffix.casefold() not in VIDEO_SUFFIXES:
                    continue
                real_file = child.resolve(strict=True)
                if not _inside(real_file, root):
                    continue
                relative = str(real_file.relative_to(root))
                videos[os.path.normcase(str(real_file))] = SubtitleVideoCandidate(
                    str(real_file), relative, depth, 0
                )
            except OSError as error:
                complete = False
                errors.append(str(error))
    ordered = tuple(sorted(videos.values(), key=lambda item: _key(item.relative_path)))
    return SubtitleVideoRootIndex(str(root), ordered, complete, False, tuple(errors), True)


def index_subtitle_video_root(
    search_root: str | Path,
    *,
    cancel_event: Event | None = None,
) -> SubtitleVideoRootIndex:
    """Build a whole-root index with one visit per directory."""
    raw_root = Path(search_root)
    try:
        root = raw_root.resolve(strict=True)
    except OSError as error:
        return SubtitleVideoRootIndex(str(raw_root), (), False, False, (str(error),))
    if not root.is_dir():
        return SubtitleVideoRootIndex(str(root), (), False, False, ("search root is not a directory",))
    direct, children, complete, cancelled, errors = _collect_direct(root, cancel_event)
    if cancelled:
        return SubtitleVideoRootIndex(str(root), tuple(direct), False, True, tuple(errors))
    return _collect_descendants(
        root,
        direct,
        children,
        initial_complete=complete,
        initial_errors=errors,
        cancel_event=cancel_event,
    )


def _pick(
    index: SubtitleVideoRootIndex,
    subtitle_path: str | Path,
    *,
    local_only: bool = False,
) -> SubtitleVideoMatchResult:
    subtitle = Path(subtitle_path)
    try:
        root = Path(index.search_root).resolve(strict=True)
        if subtitle.parent.resolve(strict=True) != root:
            return SubtitleVideoMatchResult("incomplete", str(root), scan_complete=False)
    except OSError:
        return SubtitleVideoMatchResult("incomplete", index.search_root, scan_complete=False)
    if index.cancelled:
        return SubtitleVideoMatchResult("cancelled", str(root), scan_complete=False)
    full = _key(subtitle.stem)
    reduced_raw = strip_valid_language_suffix(subtitle.stem)
    reduced = _key(reduced_raw) if reduced_raw else None
    for priority in (1, 2, 3, 4):
        if local_only and priority > 2:
            break
        expected = full if priority in {1, 3} else reduced
        if expected is None:
            continue
        local = priority in {1, 2}
        found = [
            item
            for item in index.videos
            if _key(Path(item.path).stem) == expected
            and ((item.depth == 0) == local)
        ]
        if priority in {3, 4} and found:
            shallowest = min(item.depth for item in found)
            found = [item for item in found if item.depth == shallowest]
        if not found:
            continue
        found = sorted({item.path: item for item in found}.values(), key=lambda item: _key(item.relative_path))
        candidates = tuple(
            SubtitleVideoCandidate(item.path, item.relative_path, item.depth, priority)
            for item in found
        )
        if not index.scan_complete:
            return SubtitleVideoMatchResult("incomplete", str(root), candidates, scan_complete=False, errors=index.errors)
        if len(candidates) > 1:
            return SubtitleVideoMatchResult("ambiguous", str(root), candidates)
        if index.scan_complete:
            return SubtitleVideoMatchResult("linked", str(root), candidates)
        return SubtitleVideoMatchResult(
            "incomplete", str(root), candidates, scan_complete=False, errors=index.errors
        )
    if index.cancelled:
        return SubtitleVideoMatchResult("cancelled", str(root), scan_complete=False)
    if not index.scan_complete:
        return SubtitleVideoMatchResult("incomplete", str(root), scan_complete=False, errors=index.errors)
    return SubtitleVideoMatchResult("not_found", str(root))


def _root_index_for_batch(
    subtitle_paths: tuple[str | Path, ...] | list[str | Path],
    root: Path,
    cancel_event: Event | None,
) -> tuple[SubtitleVideoRootIndex, dict[str, SubtitleVideoMatchResult]]:
    direct, children, complete, cancelled, errors = _collect_direct(root, cancel_event)
    direct_index = SubtitleVideoRootIndex(str(root), tuple(direct), complete, cancelled, tuple(errors))
    local_results: dict[str, SubtitleVideoMatchResult] = {}
    for raw in subtitle_paths:
        key = str(raw)
        local_results[key] = _pick(direct_index, raw, local_only=True)
    needs_recursive = any(
        result.state in {"not_found"} for result in local_results.values()
    )
    if cancelled or not needs_recursive or not complete:
        return direct_index, local_results
    index = _collect_descendants(
        root,
        direct,
        children,
        initial_complete=complete,
        initial_errors=errors,
        cancel_event=cancel_event,
    )
    return index, local_results


def discover_subtitle_videos_batch_with_index(
    subtitle_paths: tuple[str | Path, ...] | list[str | Path],
    *,
    search_root: str | Path,
    cancel_event: Event | None = None,
) -> tuple[dict[str, SubtitleVideoMatchResult], SubtitleVideoRootIndex]:
    """Resolve a same-root batch with one root scan and at most one recursion."""
    raw_root = Path(search_root)
    try:
        root = raw_root.resolve(strict=True)
    except OSError as error:
        return {
            str(path): SubtitleVideoMatchResult("incomplete", str(raw_root), scan_complete=False, errors=(str(error),))
            for path in subtitle_paths
        }, SubtitleVideoRootIndex(str(raw_root), (), False, False, (str(error),))
    if not root.is_dir():
        return {
            str(path): SubtitleVideoMatchResult("incomplete", str(root), scan_complete=False)
            for path in subtitle_paths
        }, SubtitleVideoRootIndex(str(root), (), False, False, ("search root is not a directory",))
    valid_paths: list[str | Path] = []
    invalid: dict[str, SubtitleVideoMatchResult] = {}
    for raw in subtitle_paths:
        try:
            if Path(raw).parent.resolve(strict=True) != root:
                invalid[str(raw)] = SubtitleVideoMatchResult(
                    "incomplete", str(root), scan_complete=False
                )
            else:
                valid_paths.append(raw)
        except OSError as error:
            invalid[str(raw)] = SubtitleVideoMatchResult(
                "incomplete", str(root), scan_complete=False, errors=(str(error),)
            )
    if not valid_paths:
        return invalid, SubtitleVideoRootIndex(str(root), (), False)
    index, local_results = _root_index_for_batch(valid_paths, root, cancel_event)
    output: dict[str, SubtitleVideoMatchResult] = dict(invalid)
    for raw in valid_paths:
        key = str(raw)
        local = local_results.get(key)
        if local is not None and local.state != "not_found":
            output[key] = local
        elif index.cancelled:
            output[key] = SubtitleVideoMatchResult("cancelled", str(root), scan_complete=False)
        elif index is not None and index.videos:
            output[key] = _pick(index, raw)
        else:
            output[key] = _pick(index, raw)
    return output, index


def discover_subtitle_videos_batch(
    subtitle_paths: tuple[str | Path, ...] | list[str | Path],
    *,
    search_root: str | Path,
    cancel_event: Event | None = None,
) -> dict[str, SubtitleVideoMatchResult]:
    """Convenience wrapper when the caller does not need to retain the index."""
    results, _index = discover_subtitle_videos_batch_with_index(
        subtitle_paths, search_root=search_root, cancel_event=cancel_event
    )
    return results


def discover_subtitle_video(
    subtitle_path: str | Path,
    *,
    search_root: str | Path | None = None,
    cancel_event: Event | None = None,
) -> SubtitleVideoMatchResult:
    """Resolve one subtitle, returning a local match before descending."""
    subtitle = Path(subtitle_path)
    raw_root = Path(search_root) if search_root is not None else subtitle.parent
    try:
        root = raw_root.resolve(strict=True)
        if subtitle.parent.resolve(strict=True) != root:
            return SubtitleVideoMatchResult("incomplete", str(root), scan_complete=False)
    except OSError as error:
        return SubtitleVideoMatchResult("incomplete", str(raw_root), scan_complete=False, errors=(str(error),))
    if not root.is_dir():
        return SubtitleVideoMatchResult("incomplete", str(root), scan_complete=False)
    direct, children, complete, cancelled, errors = _collect_direct(root, cancel_event)
    direct_index = SubtitleVideoRootIndex(str(root), tuple(direct), complete, cancelled, tuple(errors))
    local = _pick(direct_index, subtitle, local_only=True)
    if local.state != "not_found":
        return local
    if cancelled:
        return SubtitleVideoMatchResult("cancelled", str(root), scan_complete=False)
    if not complete:
        return SubtitleVideoMatchResult("incomplete", str(root), scan_complete=False, errors=tuple(errors))
    index = _collect_descendants(
        root,
        direct,
        children,
        initial_complete=complete,
        initial_errors=errors,
        cancel_event=cancel_event,
    )
    return _pick(index, subtitle)


__all__ = [
    "SubtitleVideoCandidate",
    "SubtitleVideoMatchResult",
    "SubtitleVideoRootIndex",
    "discover_subtitle_video",
    "discover_subtitle_videos_batch",
    "discover_subtitle_videos_batch_with_index",
    "index_subtitle_video_root",
    "strip_valid_language_suffix",
]
