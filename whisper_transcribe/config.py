"""Hard-coded defaults and native user-settings Whisper parameters.

参数有两类，均写入系统用户配置的 whisper_transcribe 子键下，由本模块
load_params() 读取：

  vad              —— VAD 语音活动检测参数
  timestamp_repair —— Whisper SRT 长时间戳后处理修复参数
  srt_postprocess  —— Whisper SRT 文本后处理参数
  whisper_cli      —— whisper-cli 全部可调参数（Whisper CPP cuBLAS / 1.8.4 参数一致，
                      不区分后端；基础参数参考 --help，高级参数采用用户指定基线）

UI 控制的活动值（output/backend/max_parallel_jobs/auto_import/auto_translate_results）由 GUI 写入
whisper_transcribe 顶层；全部可调转录参数均可在 GUI 写回 vad /
timestamp_repair / srt_postprocess / whisper_cli。

VAD 默认值采用运营方指定的数值（与 whisper-cli 自带的
0.50/250/100/FLT_MAX/30/0.10 不同；后者见 SubtitleEdit 的
src/ui/Assets/SpeechToText/WhisperCPP.txt:54-61 及 `whisper-cli.exe --help` 实跑确认）。
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, Mapping


log = logging.getLogger("whisper_transcribe")

# whisper-cli 输出格式 flag（whisper-cli --help 实跑确认）。
OUTPUT_FORMAT_FLAGS = {
    "srt": "--output-srt",
    "vtt": "--output-vtt",
    "txt": "--output-txt",
    "lrc": "--output-lrc",
    "csv": "--output-csv",
    "json": "--output-json",
    "json-full": "--output-json-full",
}

# whisper-cli names both JSON output modes differently, but writes .json for both.
OUTPUT_FORMAT_EXTENSIONS = {
    "srt": ".srt",
    "vtt": ".vtt",
    "txt": ".txt",
    "lrc": ".lrc",
    "csv": ".csv",
    "json": ".json",
    "json-full": ".json",
}

# ffmpeg 预处理参数：任意输入 -> 16kHz mono wav（含 volume=1.75 增益，
# 对齐 SubtitleEdit 的 SpeechToTextViewModel.cs:3902-3903）。
FFMPEG_WAVE_ARGS = [
    "-vn", "-ar", "16000", "-ac", "1", "-ab", "32k",
    "-af", "volume=1.75", "-f", "wav",
]

# 后端选择。说的是组件（whisper-cuda / whisper-cpu），不是某个固定目录——两者都先从
# 托管库 local_data/components/ 解析，旧目录 CppCuBlas/、Cpp/ 只是兜底候选。
#   auto  -> 优先 GPU(whisper-cuda)，GPU 失败回退 CPU(whisper-cpu)
#   cuda  -> 强制 whisper-cuda（失败仍回退 CPU）
#   cpu   -> 仅 whisper-cpu
BACKEND_DEFAULT = "auto"
BACKENDS = ("auto", "cuda", "cpu")


def stop_flag_path(input_path: str, job_token: str) -> str:
    """Return the per-run stop marker; input paths alone are not unique jobs."""
    p = Path(input_path)
    return str(p.with_name(f"{p.name}.{job_token}.whisper_stop"))

# GPU/CUDA 相关失败的关键词，命中则触发 auto/cuda 回退到 CPU。
GPU_FAILURE_KEYWORDS = (
    "cuda", "gpu", "cublas", "cudart", "nvrtc",
    "out of memory", "no cuda-capable",
)

# 运营方指定的 VAD 默认值；每一项均可通过 JSON 覆盖。
# 键名对齐 whisper-cli --vad-* flag（去掉前缀），model 为 silero VAD 模型路径。
DEFAULT_VAD = {
    "enabled": True,
    "threshold": 0.55,
    "min_speech_duration_ms": 300,
    "min_silence_duration_ms": 300,
    "max_speech_duration_s": 7.0,
    "speech_pad_ms": 100,
    "samples_overlap": 0.21,
    "model": "",
}

# Whisper SRT 时间戳质量修复。该配置不是 whisper-cli 原生参数，作为输出后处理使用。
DEFAULT_TIMESTAMP_REPAIR = {
    "enabled": True,
    "min_duration_ms": 800,
    "max_duration_ratio": 2.0,
}

# Whisper SRT 文本后处理。该配置不是 whisper-cli 原生参数。
DEFAULT_SRT_POSTPROCESS = {
    "remove_punctuation_only_cues": True,
    "remove_trailing_period": False,
}

# whisper-cli 基础参数默认值参考 1.8.4 / cuBLAS --help；高级参数采用用户指定基线。
# 两者参数一致，不区分后端。
# 布尔默认 false 的项，true 时追加 flag；数值/字符串非空才追加（见 transcriber 拼装规则）。
DEFAULT_WHISPER_CLI = {
    # —— 原 UI 控制，现并入 JSON ——
    "model": "",                  # 留空则回落环境变量 WHISPER_MODEL
    "language": "auto",           # 'auto' 自动检测
    "translate": False,           # 翻译为英文
    "no_gpu": False,              # -ng 禁用 GPU
    "output_format": "srt",       # 见 OUTPUT_FORMAT_FLAGS
    "print_progress": True,       # --print-progress
    # —— 计算 ——
    "threads": 4,                 # -t
    "processors": 1,              # -p
    "offset_t": 0,                # -ot 毫秒
    "offset_n": 0,                # -on 段索引
    "duration": 0,                # -d 毫秒，0=全部
    "max_context": 64,            # -mc
    "max_len": 74,                # -ml 字符
    "split_on_word": True,        # -sow
    # —— 解码 ——
    "best_of": 5,                 # -bo
    "beam_size": 5,               # -bs
    "audio_ctx": 0,               # -ac，0=全部
    "word_thold": 0.01,           # -wt
    "entropy_thold": 2.40,        # -et
    "logprob_thold": -1.00,       # -lpt
    "no_speech_thold": 0.60,      # -nth
    "temperature": 0.00,          # -tp
    "temperature_inc": 0.20,      # -tpi
    # —— 开关 ——
    "debug_mode": False,          # -debug
    "diarize": False,             # -di 立体声
    "tinydiarize": False,         # -tdrz（需 tdrz 模型）
    "no_fallback": False,         # -nf
    "output_words": False,        # -owts karaoke
    "no_prints": False,           # -np
    "print_special": False,       # -ps
    "print_colors": False,        # -pc
    "print_confidence": False,    # --print-confidence
    "no_timestamps": False,       # -nt
    "detect_language": False,     # -dl 检测后退出
    "log_score": False,           # -ls
    "flash_attn": True,           # -fa
    "suppress_nst": True,         # -sns 抑制非语音 token
    # —— 字符串 ——
    "font_path": "",              # -fp karaoke 字体
    "prompt": "",                # --prompt 初始提示
    "ov_e_device": "CPU",         # -oved OpenVINO 设备
    "dtw": "",                    # -dtw token 级时间戳
    "suppress_regex": "",         # --suppress-regex
    "grammar": "",                # --grammar GBNF
    "grammar_rule": "",           # --grammar-rule
    "grammar_penalty": 100.0,     # --grammar-penalty
    # —— 由 output_format 统一控制，请勿手动开启 ——
    "output_csv": False,          # -ocsv（output_format=csv 时自动启用）
    "output_json": False,         # -oj（output_format=json 时自动启用）
    "output_json_full": False,    # -ojf（output_format=json-full 时自动启用）
}

# 参数说明（中文）。保存在系统配置的 _readme 子键，供 GUI 展示时参考。
PARAMS_README = {
    "说明": (
        "本节点为 whisper-cli 可调参数；修改后下次开始转录时生效。"
        "Whisper CPP cuBLAS 与 Whisper CPP 1.8.4 参数完全一致，不区分后端。"
        "GUI 已开放全部可调参数，高级参数页会写回本节点；也可直接编辑 JSON。"
    ),
    "活动值": (
        "output / backend / max_parallel_jobs / auto_import / auto_translate_results "
        "由 GUI 持久化写入本节点顶层。"
        "input 文件列表仅在当前对话框内有效，不写入 JSON。"
        "model / language / translate / output_format / print_progress 等常用项由 GUI 写回 whisper_cli。"
    ),
    "max_parallel_jobs": "int，GUI 批量转录时同时运行的 whisper-cli 进程数上限（默认 2）。",
    "vad": {
        "enabled": "bool，是否启用 VAD（默认 true）。",
        "threshold": "float 0~1，语音概率阈值，高于此判定为语音（默认 0.55）。",
        "min_speech_duration_ms": "int，最短语音段毫秒数，短于此丢弃（默认 300）。",
        "min_silence_duration_ms": "int，最短静音毫秒数，达到即切分语音段（默认 300）。",
        "max_speech_duration_s": "float，单段最长语音秒数，超过则强制切分（默认 7）。",
        "speech_pad_ms": "int，语音段前后填充毫秒数（默认 100）。",
        "samples_overlap": "float 0~1，相邻 VAD 片段的音频重叠时长，单位为秒（默认 0.21；0.10 表示 100 毫秒）。",
        "model": "str，silero VAD 模型路径；留空则自动探测 ggml-silero-v*.bin。",
    },
    "timestamp_repair": {
        "enabled": "bool，是否启用 Whisper SRT 长时间戳后处理修复（默认 true）。",
        "min_duration_ms": "int，按文本估测出的最小字幕时长毫秒数（默认 800）。",
        "max_duration_ratio": "float，实际时长达到估测时长的多少倍才修复（默认 2.0）。",
    },
    "srt_postprocess": {
        "remove_punctuation_only_cues": "bool，是否删除仅含 Unicode 标点的单行 SRT 字幕并重排编号（默认 true）。",
        "remove_trailing_period": "bool，是否移除每条 SRT 字幕末尾的 。或 .（默认 false）。"
        # max_len 收紧后 cue 多在句子边界结束，句号落到末尾；再剥掉就等于系统性删除句末句号。,
    },
    "whisper_cli": {
        "_计算": "线程/进程/时间偏移/段长等",
        "threads": "int (-t)，计算线程数（默认 4）。",
        "processors": "int (-p)，并行处理器数（默认 1）。",
        "offset_t": "int (-ot)，时间起点偏移毫秒（默认 0）。",
        "offset_n": "int (-on)，段索引偏移（默认 0）。",
        "duration": "int (-d)，处理音频时长毫秒，0=全部（默认 0）。",
        "max_context": "int (-mc)，文本上下文 token 上限，-1=无限（默认 64）。",
        "max_len": "int (-ml)，单段最大字符数，0=不限（默认 74，配合 split_on_word 只在词边界切）。",
        "split_on_word": "bool (-sow)，按词而非 token 切分（默认 true，避免切在词中间）。",
        "_解码": "候选/束搜索/阈值/温度",
        "best_of": "int (-bo)，保留最佳候选数（默认 5）。",
        "beam_size": "int (-bs)，束搜索宽度（默认 5）。",
        "audio_ctx": "int (-ac)，音频上下文大小，0=全部（默认 0）。",
        "word_thold": "float (-wt)，词时间戳概率阈值（默认 0.01）。",
        "entropy_thold": "float (-et)，解码失败熵阈值（默认 2.40）。",
        "logprob_thold": "float (-lpt)，解码失败对数概率阈值（默认 -1.00）。",
        "no_speech_thold": "float (-nth)，无语音阈值（默认 0.60）。",
        "temperature": "float (-tp)，采样温度 0~1（默认 0.00）。",
        "temperature_inc": "float (-tpi)，温度回退增量 0~1（默认 0.20）。",
        "_开关": "布尔 flag，true 时启用",
        "model": "str (-m)，whisper 模型路径或 Cpp/Models 下裸名；留空回落环境变量。",
        "language": "str (-l)，语言代码，'auto' 自动检测（默认 auto）。",
        "translate": "bool (-tr)，翻译为英文（默认 false）。",
        "no_gpu": "bool (-ng)，禁用 GPU 强制 CPU（默认 false）。",
        "output_format": "str，输出格式：srt/vtt/txt/lrc/csv/json/json-full（默认 srt）。",
        "print_progress": "bool (-pp)，打印进度（默认 true）。",
        "debug_mode": "bool (-debug)，调试模式，dump log_mel 等（默认 false）。",
        "diarize": "bool (-di)，立体声双说话人区分（默认 false）。",
        "tinydiarize": "bool (-tdrz)，启用 tinydiarize，需 tdrz 模型（默认 false）。",
        "no_fallback": "bool (-nf)，禁用温度回退（默认 false）。",
        "output_words": "bool (-owts)，输出 karaoke 脚本（默认 false）。",
        "no_prints": "bool (-np)，除结果外不打印（默认 false）。",
        "print_special": "bool (-ps)，打印特殊 token（默认 false）。",
        "print_colors": "bool (-pc)，彩色打印（默认 false）。",
        "print_confidence": "bool (--print-confidence)，打印置信度（默认 false）。",
        "no_timestamps": "bool (-nt)，不打印时间戳（默认 false）。",
        "detect_language": "bool (-dl)，仅检测语言后退出（默认 false）。",
        "log_score": "bool (-ls)，记录 token 最佳解码分数（默认 false）。",
        "flash_attn": "bool (-fa)，flash attention（默认 true）。",
        "suppress_nst": "bool (-sns)，抑制非语音 token（默认 true）。",
        "_字符串": "路径/提示/正则/语法",
        "font_path": "str (-fp)，karaoke 等宽字体路径（默认空）。",
        "prompt": "str (--prompt)，初始提示，最多 n_text_ctx/2 token（默认空）。",
        "ov_e_device": "str (-oved)，OpenVINO 编码设备（默认 CPU）。",
        "dtw": "str (-dtw)，token 级时间戳模型名（默认空）。",
        "suppress_regex": "str (--suppress-regex)，匹配需抑制 token 的正则（默认空）。",
        "grammar": "str (--grammar)，引导解码的 GBNF 语法（默认空）。",
        "grammar_rule": "str (--grammar-rule)，顶层 GBNF 规则名（默认空）。",
        "grammar_penalty": "float (--grammar-penalty)，非语法 token logits 缩放（默认 100.0）。",
        "_勿手动": "由 output_format 统一控制",
        "output_csv": "bool (-ocsv)，output_format=csv 时自动启用，请勿手动开启。",
        "output_json": "bool (-oj)，output_format=json 时自动启用，请勿手动开启。",
        "output_json_full": "bool (-ojf)，output_format=json-full 时自动启用，请勿手动开启。",
    },
}


def default_params_block() -> dict:
    """返回带 _readme 的默认参数块，供 GUI 初始化系统配置。"""
    return {
        "_readme": PARAMS_README,
        "max_parallel_jobs": 2,
        "vad": dict(DEFAULT_VAD),
        "timestamp_repair": dict(DEFAULT_TIMESTAMP_REPAIR),
        "srt_postprocess": dict(DEFAULT_SRT_POSTPROCESS),
        "whisper_cli": dict(DEFAULT_WHISPER_CLI),
    }


def load_params(data: Mapping[str, Any] | None = None) -> dict:
    """Return validated Whisper parameters from native settings or a mapping.

    返回结构：{"vad": {...}, "timestamp_repair": {...}, "srt_postprocess": {...}, "whisper_cli": {...}}。
    缺失键用 DEFAULT_* 补齐；传入 mapping 用于调用方的临时覆盖。
    """
    vad = dict(DEFAULT_VAD)
    timestamp_repair = dict(DEFAULT_TIMESTAMP_REPAIR)
    srt_postprocess = dict(DEFAULT_SRT_POSTPROCESS)
    cli = dict(DEFAULT_WHISPER_CLI)
    if data is None:
        from subforge_app.user_settings import load_user_settings

        data = load_user_settings()
    wt = data.get("whisper_transcribe") if isinstance(data, Mapping) else None
    if isinstance(wt, Mapping):
        jv = wt.get("vad")
        if isinstance(jv, Mapping):
            vad.update({k: v for k, v in jv.items() if k in DEFAULT_VAD})
        jr = wt.get("timestamp_repair")
        if isinstance(jr, Mapping):
            timestamp_repair.update({k: v for k, v in jr.items() if k in DEFAULT_TIMESTAMP_REPAIR})
        jp = wt.get("srt_postprocess")
        if isinstance(jp, Mapping):
            srt_postprocess.update({k: v for k, v in jp.items() if k in DEFAULT_SRT_POSTPROCESS})
        jc = wt.get("whisper_cli")
        if isinstance(jc, Mapping):
            cli.update({k: v for k, v in jc.items() if k in DEFAULT_WHISPER_CLI})
    _validate_mapping(vad, DEFAULT_VAD, "vad")
    _validate_mapping(timestamp_repair, DEFAULT_TIMESTAMP_REPAIR, "timestamp_repair")
    _validate_mapping(srt_postprocess, DEFAULT_SRT_POSTPROCESS, "srt_postprocess")
    _validate_mapping(cli, DEFAULT_WHISPER_CLI, "whisper_cli")
    if cli["output_format"] not in OUTPUT_FORMAT_FLAGS:
        log.warning("whisper_cli.output_format 非法，回退默认值: %r", cli["output_format"])
        cli["output_format"] = DEFAULT_WHISPER_CLI["output_format"]
    if not cli["language"].strip():
        cli["language"] = DEFAULT_WHISPER_CLI["language"]

    numeric_ranges = {
        "threshold": (0.0, 1.0),
        "min_speech_duration_ms": (0, None),
        "min_silence_duration_ms": (0, None),
        "max_speech_duration_s": (0.0, None),
        "speech_pad_ms": (0, None),
        "samples_overlap": (0.0, 1.0),
    }
    for key, (minimum, maximum) in numeric_ranges.items():
        value = vad[key]
        if value < minimum or (maximum is not None and value > maximum):
            log.warning("vad.%s 超出范围，回退默认值: %r", key, value)
            vad[key] = DEFAULT_VAD[key]
    cli_integer_ranges = {
        "threads": (1, None),
        "processors": (1, None),
        "offset_t": (0, None),
        "offset_n": (0, None),
        "duration": (0, None),
        "max_context": (-1, None),
        "max_len": (0, None),
        "best_of": (1, None),
        "beam_size": (1, None),
        "audio_ctx": (0, None),
    }
    for key, (minimum, maximum) in cli_integer_ranges.items():
        value = cli[key]
        if value < minimum or (maximum is not None and value > maximum):
            log.warning("whisper_cli.%s 超出范围，回退默认值: %r", key, value)
            cli[key] = DEFAULT_WHISPER_CLI[key]
    if timestamp_repair["max_duration_ratio"] < 1:
        log.warning("timestamp_repair.max_duration_ratio 非法，回退默认值: %r", timestamp_repair["max_duration_ratio"])
        timestamp_repair["max_duration_ratio"] = DEFAULT_TIMESTAMP_REPAIR["max_duration_ratio"]
    if timestamp_repair["min_duration_ms"] <= 0:
        log.warning("timestamp_repair.min_duration_ms 非法，回退默认值: %r", timestamp_repair["min_duration_ms"])
        timestamp_repair["min_duration_ms"] = DEFAULT_TIMESTAMP_REPAIR["min_duration_ms"]
    return {
        "vad": vad,
        "timestamp_repair": timestamp_repair,
        "srt_postprocess": srt_postprocess,
        "whisper_cli": cli,
    }


def _validate_mapping(values: dict, defaults: dict, section: str) -> None:
    """Keep hand-edited JSON from reaching subprocess argument construction unchecked."""
    for key, default in defaults.items():
        value = values.get(key)
        valid = False
        if isinstance(default, bool):
            valid = isinstance(value, bool)
        elif isinstance(default, int):
            valid = isinstance(value, int) and not isinstance(value, bool)
        elif isinstance(default, float):
            valid = (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
            )
            if valid:
                values[key] = float(value)
        elif isinstance(default, str):
            valid = isinstance(value, str)
        if not valid:
            log.warning("%s.%s 类型非法，回退默认值: %r", section, key, value)
            values[key] = default
