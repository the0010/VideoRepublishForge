from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import chardet
from .line_splitter import EMPTY_PLACEHOLDER

# 时间轴。严格的 ``\d{2}:\d{2}:\d{2},\d{3}`` 会把真实工具产出的常见变体判成非法
# ——单位数小时 ``0:00:01,000``、用 ``.`` 作小数分隔的 ``00:00:01.000``、超过 99
# 小时的长片——于是 strict 模式拒收整份其实完全可读的文件。这里放宽接受面，再由
# :func:`normalize_timestamp` 归一回 ``HH:MM:SS,mmm`` 写进 :class:`Subtitle`，
# 导出格式因此不受影响。
TIMESTAMP_PATTERN = re.compile(
    r"(\d{1,3}:\d{2}:\d{2}[,.]\d{1,3})\s*-->\s*(\d{1,3}:\d{2}:\d{2}[,.]\d{1,3})"
)

_TIMESTAMP_PARTS_RE = re.compile(r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})")


def normalize_timestamp(value: str) -> str:
    """把已被 :data:`TIMESTAMP_PATTERN` 接受的时间轴写成 ``HH:MM:SS,mmm``。

    小时不足两位补零（超过两位原样保留，长片是合法的），小数分隔符统一成逗号，
    毫秒右侧补零（``,5`` 是 500ms，不是 5ms）。
    """
    match = _TIMESTAMP_PARTS_RE.fullmatch(value.strip())
    if not match:
        return value
    hours, minutes, seconds, millis = match.groups()
    return f"{int(hours):02d}:{minutes}:{seconds},{millis.ljust(3, '0')}"

# Block separator. The blank line between two cues is very often *not* a bare
# ``\n\n``: editors, transcoders and hand edits leave spaces or tabs on it. A
# strict ``\n\n+`` would then merge the next cue's id, timestamp and body into
# the previous cue's text and lose that cue entirely, so the blank line is
# allowed to carry horizontal whitespace.
BLOCK_SEPARATOR_PATTERN = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)*")

# Diagnostic reason codes. They intentionally describe *shape*, never content,
# so a diagnostic can be logged or shown without leaking subtitle bodies.
REASON_INCOMPLETE_BLOCK = "incomplete_block"
REASON_INVALID_ID = "invalid_id"
REASON_INVALID_TIMESTAMP = "invalid_timestamp"
REASON_DUPLICATE_ID = "duplicate_id"
REASON_EMBEDDED_CUE = "embedded_cue"


@dataclass
class Subtitle:
    id: int
    start: str
    end: str
    text: str


@dataclass(frozen=True)
class SrtDiagnostic:
    """One dropped/repaired cue. ``detail`` never contains subtitle text."""

    block_index: int
    reason: str
    detail: str


class SrtParseError(ValueError):
    """Raised by strict parsing when at least one cue could not be read."""

    def __init__(self, message: str, diagnostics: List[SrtDiagnostic]):
        super().__init__(message)
        self.diagnostics = list(diagnostics)


#: chardet 判定低于这个置信度时不予采信，回到 UTF-8。
MIN_ENCODING_CONFIDENCE = 0.8


def detect_encoding(file_path: str) -> str:
    """判定 SRT 文件编码。

    顺序是 BOM -> UTF-8 实解 -> chardet（带置信度门槛）。**先试 UTF-8**是关键：
    单字节编码（``windows-125x`` / ``ISO-8859-x``）解码任何字节序列都不会抛
    ``UnicodeDecodeError``，所以调用方 ``except UnicodeDecodeError`` 那道兜底
    对"把 UTF-8 误判成单字节编码"这一最常见的误判形态完全无效——整份字幕会变成
    乱码而不报任何错。UTF-8 能解通就直接采用，误判在这里就没了发生的机会。
    """
    raw = Path(file_path).read_bytes()
    if raw[:3] == b"\xef\xbb\xbf":
        logger.info(f"[srt_parser:detect_encoding] 检测到 BOM，编码: utf-8-sig | 文件: {file_path}")
        return "utf-8-sig"
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        logger.info(f"[srt_parser:detect_encoding] UTF-8 解码通过 | 文件: {file_path}")
        return "utf-8"

    result = chardet.detect(raw) or {}
    encoding = result.get("encoding") or ""
    try:
        confidence = float(result.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    if not encoding or confidence < MIN_ENCODING_CONFIDENCE:
        logger.warning(
            "[srt_parser:detect_encoding] 判定不可信，回退 utf-8 | 判定: %s | 置信度: %.2f | 文件: %s",
            encoding or "(无)", confidence, file_path,
        )
        return "utf-8"
    logger.info(
        f"[srt_parser:detect_encoding] 检测编码: {encoding} (置信度 {confidence:.2f}) | 文件: {file_path}"
    )
    return encoding


def _find_embedded_cue_line(text_lines: List[str]) -> Optional[int]:
    """Locate another cue's ``id + timestamp`` pair inside a cue body.

    Whenever a separator is not recognised the following cue is merged into the
    previous cue's text, which silently drops that cue's id and timestamps from
    the export. Only the unambiguous shape counts (a digits-only line directly
    followed by a valid timestamp line) so numbers inside real subtitle text are
    never flagged. Returns the 1-based line number, or ``None``.
    """
    for index in range(len(text_lines) - 1):
        if not text_lines[index].strip().isdigit():
            continue
        if TIMESTAMP_PATTERN.match(text_lines[index + 1].strip()):
            return index + 1
    return None


def parse_with_diagnostics(
    file_path: str,
) -> Tuple[List[Subtitle], List[SrtDiagnostic]]:
    """Lenient parse that reports every cue it had to drop.

    Silently skipping a malformed cue permanently loses that line on export,
    so the caller always receives the list of what was dropped and decides
    whether to continue.
    """
    encoding = detect_encoding(file_path)
    try:
        content = Path(file_path).read_text(encoding=encoding)
    except (UnicodeDecodeError, LookupError):
        content = Path(file_path).read_text(encoding="utf-8", errors="replace")

    content = content.replace("\r\n", "\n").replace("\r", "\n")
    if content.startswith("\ufeff"):
        content = content[1:]

    stripped = content.strip()
    blocks = BLOCK_SEPARATOR_PATTERN.split(stripped) if stripped else []
    subtitles: List[Subtitle] = []
    diagnostics: List[SrtDiagnostic] = []

    seen_ids = set()
    for block_index, block in enumerate(blocks, start=1):
        lines = block.strip().split("\n")
        if len(lines) < 2:
            diagnostics.append(SrtDiagnostic(
                block_index,
                REASON_INCOMPLETE_BLOCK,
                f"块 {block_index} 只有 {len(lines)} 行，缺少序号或时间轴",
            ))
            continue

        id_line = lines[0].strip()
        if not id_line.isdigit():
            diagnostics.append(SrtDiagnostic(
                block_index,
                REASON_INVALID_ID,
                f"块 {block_index} 的序号行不是数字（长度 {len(id_line)}）",
            ))
            continue
        sub_id = int(id_line)
        if sub_id in seen_ids:
            diagnostics.append(SrtDiagnostic(
                block_index,
                REASON_DUPLICATE_ID,
                f"块 {block_index} 的字幕 ID {sub_id} 重复",
            ))
            continue

        ts_match = TIMESTAMP_PATTERN.match(lines[1].strip())
        if not ts_match:
            diagnostics.append(SrtDiagnostic(
                block_index,
                REASON_INVALID_TIMESTAMP,
                f"块 {block_index}（ID {sub_id}）的时间轴格式不合法",
            ))
            continue

        start = normalize_timestamp(ts_match.group(1))
        end = normalize_timestamp(ts_match.group(2))

        text_lines = lines[2:]
        text = "\n".join(text_lines)

        embedded_line = _find_embedded_cue_line(text_lines)
        if embedded_line is not None:
            # The cue is still returned by the lenient parse (dropping it would
            # lose the text as well), but strict mode must never wave it through.
            diagnostics.append(SrtDiagnostic(
                block_index,
                REASON_EMBEDDED_CUE,
                f"块 {block_index}（ID {sub_id}）的正文第 {embedded_line} 行起"
                f"嵌入了另一条字幕的序号与时间轴，分隔空行可能缺失",
            ))

        subtitles.append(Subtitle(id=sub_id, start=start, end=end, text=text))
        seen_ids.add(sub_id)

    first_id = subtitles[0].id if subtitles else None
    last_id = subtitles[-1].id if subtitles else None
    logger.info(
        "[srt_parser:parse] 解析完成: 共 %s 条字幕 | 首 ID: %s | 末 ID: %s | 异常块: %s",
        len(subtitles), first_id, last_id, len(diagnostics),
    )
    return subtitles, diagnostics


def parse(file_path: str, strict: bool = True) -> List[Subtitle]:
    """Parse an SRT file.

    ``strict`` (the default) refuses to return a silently truncated document:
    any unreadable cue raises :class:`SrtParseError` carrying the diagnostics,
    so a malformed cue can never disappear from the export without the user
    hearing about it.
    """
    subtitles, diagnostics = parse_with_diagnostics(file_path)
    if strict and diagnostics:
        summary = "; ".join(d.detail for d in diagnostics[:5])
        if len(diagnostics) > 5:
            summary += f"; 其余 {len(diagnostics) - 5} 处省略"
        raise SrtParseError(
            f"SRT 解析发现 {len(diagnostics)} 处结构问题，已中止以避免静默丢行: {summary}",
            diagnostics,
        )
    return subtitles


def generate_bilingual(
    subtitles: List[Subtitle],
    translations: Dict[int, str],
) -> str:
    lines: List[str] = []
    for sub in subtitles:
        lines.append(str(sub.id))
        lines.append(f"{sub.start} --> {sub.end}")
        lines.append(sub.text)
        translated = translations.get(sub.id, "")
        if translated:
            lines.append(translated)
        lines.append("")

    return "\n".join(lines)


def generate_original_srt(subtitles: List[Subtitle]) -> str:
    lines: List[str] = []
    for sub in subtitles:
        lines.append(str(sub.id))
        lines.append(f"{sub.start} --> {sub.end}")
        lines.append(sub.text)
        lines.append("")
    return "\n".join(lines)


def generate_translated_srt(
    subtitles: List[Subtitle],
    translations: Dict[int, str],
) -> str:
    lines: List[str] = []
    for sub in subtitles:
        lines.append(str(sub.id))
        lines.append(f"{sub.start} --> {sub.end}")
        translated = translations.get(sub.id, EMPTY_PLACEHOLDER)
        lines.append(translated)
        lines.append("")
    return "\n".join(lines)


def write_srt(file_path: str, content: str) -> None:
    Path(file_path).write_text(content, encoding="utf-8")
