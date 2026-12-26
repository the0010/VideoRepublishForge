"""Declarative table of the speech parameters the WinUI front end may edit (S01-S08, S15).

The Qt speech page exposes these as individual widgets; the host publishes them as one table
(:data:`SPEC`) so the front end can build its controls from it and the host can validate every
change against the same ranges the Qt spin boxes use. Values live in the product's own settings
groups (``whisper_transcribe`` and ``speech_backends``); nothing here reads a file or a user
setting by itself, and defaults come from the shared modules (``whisper_transcribe.config`` and
:mod:`subforge_app.speech.settings`), never from a second copy.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from subforge_app.frontend_bridge.protocol import ProtocolError

WHISPER = "whisper_transcribe"
SPEECH = "speech_backends"


@dataclass(frozen=True)
class Param:
    key: str                      # wire key (what the front end sends and reads)
    group: str                    # section heading in the front end
    label: str
    kind: str                     # int | float | bool | text | path_file | path_dir
    path: tuple[str, ...]         # location inside the complete settings structure
    minimum: float | None = None
    maximum: float | None = None
    decimals: int = 0
    hint: str = ""
    advanced: bool = False        # restored by "恢复高级参数默认值" (same key set as the Qt page)
    nullable: bool = False        # 0 means "use the official default" and is stored as None
    extensions: tuple[str, ...] = ()
    multiline: bool = False
    #: The entry only means something while every condition holds: ``(key, expected value)`` pairs, where ``key`` is another
    #: table entry or one of :data:`EXTERNAL_KEYS` (basic parameters the front end shows elsewhere). C-H02.
    depends_on: tuple[tuple[str, Any], ...] = ()
    #: Another entry whose current value is this entry's upper limit (Qt: target seconds <= maximum seconds).
    max_ref: str = ""
    #: What the value 0 (or the lowest special value) means, shown next to the number: "官方默认（32）".
    zero_label: str = ""
    #: Unit shown after the number. Defaults to the unit written in the label's last parentheses.
    unit: str = ""

    @property
    def default(self) -> Any:
        return _default_of(self)

    def describe(self) -> dict[str, Any]:
        label, unit = self.label, self.unit
        if self.kind in {"int", "float"} and not unit:
            match = _UNIT_SUFFIX.fullmatch(label)
            if match is not None:
                label, unit = match.group("name"), match.group("unit")
        view: dict[str, Any] = {"key": self.key, "group": self.group, "label": label, "kind": self.kind,
                                "hint": self.hint, "default": self.default, "advanced": self.advanced}
        if self.kind in {"int", "float"}:
            view.update({"min": self.minimum, "max": self.maximum, "decimals": self.decimals,
                         "nullable": self.nullable})
            if unit:
                view["unit"] = unit
            if self.zero_label:
                view["zero_label"] = self.zero_label
            if self.max_ref:
                view["max_ref"] = self.max_ref
        if self.extensions:
            view["extensions"] = list(self.extensions)
        if self.multiline:
            view["multiline"] = True
        if self.depends_on:
            view["depends_on"] = [{"key": key, "equals": expected} for key, expected in self.depends_on]
        return view


_UNIT_SUFFIX = re.compile(r"(?P<name>.+?)（(?P<unit>毫秒|秒|条|字符)）")

#: Basic parameters (not table entries) that a table entry may depend on; the front end reads them from the controls it shows itself.
EXTERNAL_KEYS: frozenset[str] = frozenset({"vad_enabled", "whisper_output_format"})


def _default_of(param: Param) -> Any:
    from subforge_app.speech.settings import default_speech_settings
    from whisper_transcribe import config as wt

    if param.path[0] == WHISPER:
        tail = param.path[1:]
        if len(tail) == 1:
            return {"max_parallel_jobs": 2, "duplicate_warning_enabled": True,
                    "duplicate_warning_threshold": 10}.get(tail[0])
        section, name = tail
        table = {"vad": wt.DEFAULT_VAD, "whisper_cli": wt.DEFAULT_WHISPER_CLI,
                 "timestamp_repair": wt.DEFAULT_TIMESTAMP_REPAIR, "srt_postprocess": wt.DEFAULT_SRT_POSTPROCESS}[section]
        return table[name]
    value: Any = default_speech_settings()
    for part in param.path[1:]:
        value = value[part]
    return value


def _cli(key: str, group: str, label: str, kind: str, *, hint: str = "", advanced: bool = True, **extra: Any) -> Param:
    return Param(key, group, label, kind, (WHISPER, "whisper_cli", key), hint=hint, advanced=advanced, **extra)


def _vad(key: str, label: str, kind: str, hint: str, minimum: float, maximum: float, decimals: int = 0) -> Param:
    return Param(f"vad_{key}", "VAD 分段", label, kind, (WHISPER, "vad", key), minimum, maximum, decimals, hint, advanced=True,
                 depends_on=_VAD_ON)


_VAD_ON: tuple[tuple[str, Any], ...] = (("vad_enabled", True),)
_SRT_ONLY: tuple[tuple[str, Any], ...] = (("whisper_output_format", "srt"),)

_COMPUTE = "计算与分段"
_DECODE = "解码"
_FLAGS = "识别与输出"
_DIAG = "日志与诊断"
_TEXT = "提示、路径与语法"
_QUALITY = "质量处理"
_QWEN = "Qwen 分段与高级参数"
_AUTO = "自动化"

SPEC: tuple[Param, ...] = (
    # ---- VAD segmentation (S02) -----------------------------------------------------------------
    _vad("min_speech_duration_ms", "最短语音段（毫秒）", "int", "短于此时长的语音段将被丢弃。", 0, 3_600_000),
    _vad("min_silence_duration_ms", "最短静音（毫秒）", "int", "达到此时长的静音将切分语音段。", 0, 3_600_000),
    _vad("max_speech_duration_s", "最长语音段（秒）", "float", "超过此时长时强制切分。", 0.0, 1_000_000.0, 2),
    _vad("speech_pad_ms", "语音填充（毫秒）", "int", "每个语音段前后的扩展时长。", 0, 60_000),
    _vad("samples_overlap", "片段重叠（秒）", "float", "相邻 VAD 片段的音频重叠时长；0.10 表示 100 毫秒。", 0.0, 1.0, 2),
    # ---- compute and segmentation ---------------------------------------------------------------
    _cli("threads", _COMPUTE, "计算线程", "int", minimum=1, maximum=1024, hint="whisper-cli 计算线程数（不同于并行任务数）。"),
    _cli("processors", _COMPUTE, "处理器数", "int", minimum=1, maximum=1024, hint="whisper-cli 并行处理器数。"),
    _cli("offset_t", _COMPUTE, "时间偏移（毫秒）", "int", minimum=0, maximum=2_147_483_647, hint="从指定毫秒位置开始处理音频。"),
    _cli("offset_n", _COMPUTE, "段索引偏移", "int", minimum=0, maximum=2_147_483_647, hint="输出字幕的起始段索引偏移。"),
    _cli("duration", _COMPUTE, "处理时长（毫秒）", "int", minimum=0, maximum=2_147_483_647, hint="要处理的音频时长，0 表示全部。",
         zero_label="全部"),
    _cli("max_context", _COMPUTE, "最大上下文", "int", minimum=-1, maximum=100_000, hint="保留的文本上下文 token 数，-1 表示不限制。"),
    _cli("max_len", _COMPUTE, "最大段长（字符）", "int", minimum=0, maximum=100_000, hint="单个字幕段的最大字符数，0 表示不限制。",
         zero_label="不限制"),
    _cli("split_on_word", _COMPUTE, "按词切分", "bool", hint="按词而非 token 切分字幕段。"),
    _cli("no_gpu", _COMPUTE, "禁用 GPU", "bool", hint="仅使用 CPU 进行转录。"),
    # ---- decoding -------------------------------------------------------------------------------
    _cli("best_of", _DECODE, "最佳候选数", "int", minimum=1, maximum=1000, hint="解码时保留的最佳候选数。"),
    _cli("beam_size", _DECODE, "束搜索宽度", "int", minimum=1, maximum=1000, hint="Beam search 的宽度。"),
    _cli("audio_ctx", _DECODE, "音频上下文", "int", minimum=0, maximum=100_000, hint="音频上下文大小，0 表示全部。", zero_label="全部"),
    _cli("word_thold", _DECODE, "词时间戳阈值", "float", minimum=0.0, maximum=1.0, decimals=2, hint="词时间戳概率阈值。"),
    _cli("entropy_thold", _DECODE, "熵阈值", "float", minimum=-1000.0, maximum=1000.0, decimals=2, hint="解码失败的熵阈值。"),
    _cli("logprob_thold", _DECODE, "对数概率阈值", "float", minimum=-1000.0, maximum=1000.0, decimals=2, hint="解码失败的对数概率阈值。"),
    _cli("no_speech_thold", _DECODE, "无语音阈值", "float", minimum=0.0, maximum=1.0, decimals=2, hint="判定无语音的阈值。"),
    _cli("temperature", _DECODE, "采样温度", "float", minimum=0.0, maximum=1.0, decimals=2, hint="采样温度，范围 0 至 1。"),
    _cli("temperature_inc", _DECODE, "温度增量", "float", minimum=0.0, maximum=1.0, decimals=2, hint="温度回退增量，范围 0 至 1。"),
    _cli("grammar_penalty", _DECODE, "语法惩罚", "float", minimum=0.0, maximum=1_000_000.0, decimals=2, hint="非语法 token 的 logits 缩放值。"),
    # ---- recognition and output flags -----------------------------------------------------------
    _cli("diarize", _FLAGS, "双声道说话人区分", "bool", hint="按立体声左右声道区分两名说话人。"),
    _cli("tinydiarize", _FLAGS, "启用 tinydiarize", "bool", hint="需要兼容的 tdrz 模型。"),
    _cli("no_fallback", _FLAGS, "禁用温度回退", "bool", hint="解码失败时不尝试提高温度。"),
    _cli("output_words", _FLAGS, "输出 karaoke 脚本", "bool", hint="会额外生成 karaoke 相关输出。"),
    _cli("no_timestamps", _FLAGS, "不输出时间戳", "bool", hint="会生成不含时间戳的文本，不适用于常规字幕。"),
    _cli("detect_language", _FLAGS, "仅检测语言后退出", "bool", hint="不会生成常规字幕文件。"),
    _cli("flash_attn", _FLAGS, "启用 Flash Attention", "bool", hint="启用注意力计算加速；未勾选时使用转录工具的默认设置。"),
    _cli("suppress_nst", _FLAGS, "抑制非语音 token", "bool", hint="抑制非语音 token。"),
    # ---- diagnostics ----------------------------------------------------------------------------
    _cli("print_progress", _DIAG, "显示转录进度", "bool", hint="进度会显示在队列项目上。", advanced=False),
    _cli("debug_mode", _DIAG, "调试模式", "bool", hint="输出 log_mel 等调试数据。"),
    _cli("no_prints", _DIAG, "精简日志", "bool", hint="仅保留转录结果，隐藏常规运行信息。"),
    _cli("print_special", _DIAG, "打印特殊 token", "bool", hint="在日志中打印特殊 token。"),
    _cli("print_colors", _DIAG, "彩色日志", "bool", hint="在日志中使用 ANSI 颜色。"),
    _cli("print_confidence", _DIAG, "显示识别置信度", "bool", hint="在日志中显示识别结果的置信度。"),
    _cli("log_score", _DIAG, "记录解码分数", "bool", hint="在日志中记录 token 的最佳解码分数。"),
    # ---- prompt, paths and grammar --------------------------------------------------------------
    _cli("font_path", _TEXT, "Karaoke 字体", "text", hint="生成 karaoke 脚本时使用的等宽字体路径。"),
    _cli("prompt", _TEXT, "初始提示", "text", hint="提供词汇、背景或示例以辅助识别；长度上限为模型文本上下文的一半。", multiline=True),
    _cli("ov_e_device", _TEXT, "OpenVINO 设备", "text", hint="OpenVINO 编码推理设备名称。"),
    _cli("dtw", _TEXT, "DTW 模型", "text", hint="启用 token 级时间戳计算。"),
    _cli("suppress_regex", _TEXT, "抑制正则", "text", hint="匹配到的 token 会被抑制。"),
    _cli("grammar", _TEXT, "GBNF 语法", "text", hint="用于引导解码的 GBNF 语法。", multiline=True),
    _cli("grammar_rule", _TEXT, "顶层规则", "text", hint="GBNF 的顶层规则名。"),
    # ---- quality processing (S04) ---------------------------------------------------------------
    Param("repair_enabled", _QUALITY, "启用 SRT 时间戳修复", "bool", (WHISPER, "timestamp_repair", "enabled"),
          hint="仅适用于 SRT 输出。", depends_on=_SRT_ONLY),
    Param("repair_min_duration_ms", _QUALITY, "时间戳修复：最小时长（毫秒）", "int", (WHISPER, "timestamp_repair", "min_duration_ms"), 1, 60_000,
          depends_on=_SRT_ONLY + (("repair_enabled", True),)),
    Param("repair_max_duration_ratio", _QUALITY, "时间戳修复：最大比例", "float", (WHISPER, "timestamp_repair", "max_duration_ratio"), 1.0, 100.0, 1,
          depends_on=_SRT_ONLY + (("repair_enabled", True),)),
    Param("remove_punctuation_only_cues", _QUALITY, "删除仅含标点的字幕", "bool", (WHISPER, "srt_postprocess", "remove_punctuation_only_cues"),
          hint="删除只有一行标点符号的字幕，并重新编号；仅适用于 SRT。", depends_on=_SRT_ONLY),
    Param("remove_trailing_period", _QUALITY, "删除字幕句末句号", "bool", (WHISPER, "srt_postprocess", "remove_trailing_period"),
          hint="删除每条字幕末尾的单个「。」或「.」，保留其他标点；仅适用于 SRT。", depends_on=_SRT_ONLY),
    # ---- automation preferences (S05) -----------------------------------------------------------
    Param("duplicate_warning_enabled", _AUTO, "检查连续重复字幕并暂停自动导入", "bool", (WHISPER, "duplicate_warning_enabled")),
    Param("duplicate_warning_threshold", _AUTO, "重复阈值（条）", "int", (WHISPER, "duplicate_warning_threshold"), 1, 1000,
          hint="连续相同文本超过阈值时保留输出文件并暂停该文件的自动导入。", depends_on=(("duplicate_warning_enabled", True),)),
    # ---- Qwen segmentation, inference and model folders (S07/S08) -------------------------------
    Param("qwen_target_seconds", _QWEN, "目标片段秒数", "int", (SPEECH, "qwen3_asr", "windowing", "target_seconds"), 1, 30,
          hint="默认 20 秒，不超过最大片段秒数。", max_ref="qwen_max_seconds"),
    Param("qwen_max_seconds", _QWEN, "最大片段秒数", "int", (SPEECH, "qwen3_asr", "windowing", "max_seconds"), 1, 30,
          hint="最多 30 秒；同步限制目标片段时长。"),
    Param("qwen_line_chars", _QWEN, "字幕每行字符", "int", (SPEECH, "qwen3_asr", "cue_grouping", "line_chars"), 10, 240,
          hint="只在真实对齐单位之间分行，不超过每条字幕字符。", max_ref="qwen_max_chars"),
    Param("qwen_max_chars", _QWEN, "每条字幕字符", "int", (SPEECH, "qwen3_asr", "cue_grouping", "max_chars"), 10, 240,
          hint="单个不可再分的模型对齐单位可能超过此值。"),
    Param("qwen_pause_ms", _QWEN, "停顿分条阈值（毫秒）", "int", (SPEECH, "qwen3_asr", "cue_grouping", "pause_ms"), 100, 5000,
          hint="按模型停顿分条；文本任务沿用原文。"),
    Param("qwen_max_batch", _QWEN, "推理批大小", "int", (SPEECH, "qwen3_asr", "max_inference_batch_size"), 0, 1024,
          hint="0 使用官方默认（32）；显存不足时会有界减小批次。", nullable=True,
          zero_label="官方默认（32）"),
    Param("qwen_max_tokens", _QWEN, "最大生成 token", "int", (SPEECH, "qwen3_asr", "max_new_tokens"), 0, 32768,
          hint="0 使用官方默认（512）；截断后自动细分失败片段。", nullable=True,
          zero_label="官方默认（512）"),
    Param("qwen_model_directory", _QWEN, "Qwen3-ASR 模型目录（覆盖）", "path_dir", (SPEECH, "qwen3_asr", "model_directory_override"),
          hint="留空使用组件页中已校验的模型。"),
    Param("aligner_model_directory", _QWEN, "Qwen 对齐模型目录（覆盖）", "path_dir", (SPEECH, "qwen3_forced_aligner", "model_directory_override"),
          hint="留空使用组件页中已校验的模型。"),
    # ---- VAD model (S03) ------------------------------------------------------------------------
    Param("vad_model", "VAD 分段", "VAD 模型文件", "path_file", (WHISPER, "vad", "model"), extensions=(".bin",),
          hint="Silero 模型；留空自动探测。", depends_on=_VAD_ON),
)

BY_KEY: dict[str, Param] = {param.key: param for param in SPEC}
ADVANCED_KEYS: tuple[str, ...] = tuple(param.key for param in SPEC if param.advanced)


def _lookup(groups: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = groups
    for part in path:
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def view(whisper: Mapping[str, Any], speech: Mapping[str, Any]) -> dict[str, Any]:
    """Current value of every table entry, read from the two (normalized) settings groups."""
    groups = {WHISPER: whisper, SPEECH: speech}
    result: dict[str, Any] = {}
    for param in SPEC:
        value = _lookup(groups, param.path)
        if value is None:
            value = 0 if param.nullable else param.default
        result[param.key] = value
    return result


def describe() -> list[dict[str, Any]]:
    return [param.describe() for param in SPEC]


def _invalid(param: Param, message: str) -> ProtocolError:
    return ProtocolError("invalid_setting", f"{param.label}：{message}", field=param.key)


def coerce(param: Param, value: Any) -> Any:
    """Validate one wire value with the range the Qt widget uses; returns what is stored."""
    if param.kind == "bool":
        if type(value) is not bool:
            raise _invalid(param, "必须是开关值。")
        return value
    if param.kind == "int":
        if type(value) is not int:
            raise _invalid(param, "必须是整数。")
        if not param.minimum <= value <= param.maximum:  # type: ignore[operator]
            raise _invalid(param, f"必须在 {int(param.minimum)} 到 {int(param.maximum)} 之间。")  # type: ignore[arg-type]
        return None if param.nullable and value == 0 else value
    if param.kind == "float":
        if type(value) not in {int, float} or not math.isfinite(float(value)):
            raise _invalid(param, "必须是数字。")
        number = round(float(value), param.decimals)
        if not param.minimum <= number <= param.maximum:  # type: ignore[operator]
            raise _invalid(param, f"必须在 {param.minimum:g} 到 {param.maximum:g} 之间。")
        return number
    if not isinstance(value, str) or "\x00" in value or len(value) > (8192 if param.multiline else 1024):
        raise _invalid(param, "文字无效或过长。")
    if param.kind == "text" and not param.multiline and ("\n" in value or "\r" in value):
        raise _invalid(param, "必须是单行文字。")
    return value.strip() if param.kind in {"path_file", "path_dir"} else value


def build_changes(changes: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, dict]:
    """Group-wise nested change dicts for the table entries present in ``changes``.

    ``current`` is :func:`view` of the saved values; cross-field rules (Qwen target <= maximum,
    line <= per-cue characters) are checked on the merged result so a single edit that would only
    be valid together with another saved value is judged correctly.
    """
    groups: dict[str, dict] = {}
    merged = dict(current)
    for key, value in changes.items():
        param = BY_KEY[key]
        stored = coerce(param, value)
        merged[key] = 0 if stored is None and param.nullable else stored
        node = groups.setdefault(param.path[0], {})
        for part in param.path[1:-1]:
            node = node.setdefault(part, {})
        node[param.path[-1]] = stored
    touched = set(changes)
    if touched & {"qwen_target_seconds", "qwen_max_seconds"} and merged["qwen_target_seconds"] > merged["qwen_max_seconds"]:
        raise ProtocolError("invalid_setting", "目标片段秒数不能大于最大片段秒数。", field="qwen_target_seconds")
    if touched & {"qwen_line_chars", "qwen_max_chars"} and merged["qwen_line_chars"] > merged["qwen_max_chars"]:
        raise ProtocolError("invalid_setting", "字幕每行字符不能大于每条字幕字符。", field="qwen_line_chars")
    for key in ("qwen_model_directory", "aligner_model_directory"):
        if key in touched and merged[key]:
            from pathlib import Path

            candidate = Path(merged[key])
            if not candidate.is_absolute() or not candidate.is_dir():
                raise _invalid(BY_KEY[key], "必须是存在的目录（绝对路径），或留空。")
    if "vad_model" in touched and merged["vad_model"]:
        from pathlib import Path

        candidate = Path(merged["vad_model"])
        if not candidate.is_absolute() or not candidate.is_file():
            raise _invalid(BY_KEY["vad_model"], "必须是存在的文件（绝对路径），或留空自动探测。")
    return groups


def advanced_defaults() -> dict[str, Any]:
    """The change set that restores every advanced parameter (not quality, VAD model or Qwen)."""
    return {key: BY_KEY[key].default for key in ADVANCED_KEYS}
