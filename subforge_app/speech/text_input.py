"""Pure helpers that read and validate an explicit media/text pairing.

Shared by the Qt dialog and the WinUI speech domain; imports no Qt.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from pathlib import Path

from subforge_app.speech.contracts import SourceCue
from subforge_app.srt_parser import parse_with_diagnostics


def read_text_input(path: str) -> dict:
    source = Path(path)
    if not source.is_file():
        raise ValueError("请选择存在的 SRT 或 TXT 文件")
    if source.suffix.lower() == ".srt":
        subtitles, diagnostics = parse_with_diagnostics(str(source))
        if diagnostics or not subtitles:
            raise ValueError("所选 SRT 为空或含有无法读取的字幕条目")

        def seconds(value):
            hours, minutes, rest = value.replace(",", ".").split(":")
            return int(hours) * 3600 + int(minutes) * 60 + float(rest)

        cues = tuple(SourceCue(str(cue.id), cue.text, seconds(cue.start), seconds(cue.end)) for cue in subtitles)
        return validate_text_input({"text_path": str(source.resolve()), "text": "\n".join(cue.text for cue in cues), "source_cues": cues})
    if source.suffix.lower() == ".txt":
        return validate_text_input({"text_path": str(source.resolve()), "text": source.read_text(encoding="utf-8-sig"), "source_cues": ()})
    raise ValueError("文本文件仅支持 SRT 或 TXT")


def validate_text_input(value: dict) -> dict:
    if not isinstance(value, Mapping):
        raise ValueError("文本输入格式无效")
    text = value.get("text", "")
    cues = tuple(value.get("source_cues") or ())
    if any(not isinstance(cue, SourceCue) or not isinstance(cue.text, str) or "\x00" in cue.text
           or type(cue.start) not in (int, float) or type(cue.end) not in (int, float)
           or not math.isfinite(cue.start) or not math.isfinite(cue.end) or cue.start < 0 or cue.end <= cue.start for cue in cues):
        raise ValueError("文本包含无效的字幕条目")
    if not isinstance(text, str) or "\x00" in text:
        raise ValueError("文本包含无效字符")
    if not text.strip() and cues:
        text = "\n".join(cue.text for cue in cues)
    if not text.strip():
        raise ValueError("请添加本次视频对应的文本")
    return {"text_path": str(value.get("text_path") or ""), "text": text, "source_cues": cues}
