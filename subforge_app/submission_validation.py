"""Pure submission snapshot validation shared by the Qt form and the WinUI host.

Extracted from ``gui.components.bili_archive_form.BiliArchiveForm`` so the WinUI
submission domain checks exactly the same rules without building a widget. The Qt
form keeps its class methods as thin delegates.
"""

from __future__ import annotations

import os
from pathlib import Path

from media_sink.models import (
    ArchiveMeta,
    SubtitleTrack,
    UploadSelection,
    ValidationResult,
    validate_archive_meta,
)


def file_error(raw_path: str, kind: str) -> str | None:
    """Why a local file cannot be uploaded, or ``None`` when it is a readable, non-empty file."""
    path = Path(raw_path)
    try:
        if not path.exists():
            return f"{kind}文件不存在：{raw_path}"
        if not path.is_file():
            return f"{kind}路径不是常规文件：{raw_path}"
        if path.stat().st_size <= 0:
            return f"{kind}文件为空：{raw_path}"
        if not os.access(path, os.R_OK):
            return f"{kind}文件不可读：{raw_path}"
        with path.open("rb") as stream:
            stream.read(1)
    except OSError:
        return f"{kind}文件不可读：{raw_path}"
    return None


def snapshot_file_errors(
    video_path: str,
    cover_path: str,
    subtitles: tuple[SubtitleTrack, ...] = (),
    *,
    check_files: bool,
    probe=None,
) -> tuple[str, ...]:
    probe = probe or file_error
    errors: list[str] = []
    video_path = video_path.strip()
    if not video_path:
        errors.append("请选择要上传的视频文件。")
    elif check_files:
        video_error = probe(video_path, "视频")
        if video_error:
            errors.append(video_error)

    cover_path = cover_path.strip()
    if cover_path and check_files:
        cover_error = probe(cover_path, "封面")
        if cover_error:
            errors.append(cover_error)

    seen_languages: set[str] = set()
    for track in subtitles:
        if track.lan in seen_languages:
            errors.append(f"字幕语言 {track.lan} 重复，后一条会覆盖前一条。")
        seen_languages.add(track.lan)
        if check_files:
            subtitle_error = probe(track.path, f"字幕（{track.lan}）")
            if subtitle_error:
                errors.append(subtitle_error)
    return tuple(errors)


def validate_snapshot(
    meta: ArchiveMeta,
    selection: UploadSelection,
    *,
    check_files: bool = True,
    probe=None,
) -> ValidationResult:
    """Validate immutable snapshots, optionally probing their local files."""
    metadata_result = validate_archive_meta(meta)
    local_errors = snapshot_file_errors(
        selection.video_path,
        meta.cover_path,
        selection.subtitles,
        check_files=check_files,
        probe=probe,
    )
    return ValidationResult(
        valid=metadata_result.valid and not local_errors,
        errors=(*local_errors, *metadata_result.errors),
        warnings=metadata_result.warnings,
    )
