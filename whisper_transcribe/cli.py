"""whisper_transcribe 命令行接口。

VAD 与 whisper-cli 全部可调参数均从系统配置的 whisper_transcribe 子键
读取（见 config.load_params），CLI 不再暴露这些 flag。本 CLI 仅保留运行时必备项
与少数覆盖项；覆盖项留空时回落系统配置默认值。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from . import config, errors
from .transcriber import transcribe


def _nonnegative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("必须大于或等于 0")
    return parsed


def _vad_duration(value: str) -> float:
    parsed = float(value)
    if parsed < 0.0:
        raise argparse.ArgumentTypeError("必须大于或等于 0.0")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="whisper_transcribe",
        description="独立 whisper.cpp (whisper-cli) 命令行转录工具。"
                    "VAD 与 whisper-cli 调优参数见系统配置的 whisper_transcribe 节点。",
    )
    p.add_argument("--input", "-i", required=True, help="输入音频/视频文件路径")
    p.add_argument(
        "--output", "-o",
        help="输出目录（或文件路径）；留空则随输入文件目录，"
             "文件名 = 输入 stem + .<format>",
    )
    # 以下均为可选覆盖：留空（None）时 transcriber 回落 JSON。
    p.add_argument(
        "--format",
        choices=list(config.OUTPUT_FORMAT_FLAGS),
        default=None,
        help="覆盖输出格式（默认走 JSON 的 output_format）",
    )
    p.add_argument(
        "--language", "-l",
        default=None,
        help="覆盖语言，'auto' 自动检测（默认走 JSON 的 language）",
    )
    p.add_argument(
        "--model", "-m",
        default=None,
        help="覆盖 whisper 模型路径或裸名（默认走 JSON 的 model / 环境变量 WHISPER_MODEL）",
    )
    p.add_argument(
        "--translate", action=argparse.BooleanOptionalAction, default=None,
        help="覆盖是否翻译为英文（默认走 JSON 的 translate）",
    )
    p.add_argument(
        "--no-gpu", dest="no_gpu", action="store_true", default=None,
        help="覆盖为禁用 GPU（默认走 JSON 的 no_gpu）",
    )
    p.add_argument(
        "--gpu", dest="no_gpu", action="store_false",
        help="覆盖为允许 GPU（默认走 JSON 的 no_gpu）",
    )
    p.add_argument(
        "--whisper-cli",
        help="whisper-cli 可执行路径（或环境变量 WHISPER_CLI）",
    )
    p.add_argument(
        "--ffmpeg", help="ffmpeg 路径（或环境变量 WHISPER_FFMPEG）",
    )
    p.add_argument("--job-token", default=None, help=argparse.SUPPRESS)
    p.add_argument("--params-file", default=None, help=argparse.SUPPRESS)
    p.add_argument("--scratch-dir", default=None, help=argparse.SUPPRESS)

    b = p.add_argument_group("后端（GPU/CPU）")
    b.add_argument(
        "--backend", choices=list(config.BACKENDS), default=config.BACKEND_DEFAULT,
        help="auto=优先 GPU 失败回退 CPU；cuda=强制 GPU 后端；cpu=仅 CPU 后端（默认 auto）",
    )

    p.add_argument(
        "--no-preprocess", action="store_true",
        help="跳过 ffmpeg 16kHz mono 转码，原样喂给 whisper-cli",
    )
    p.add_argument(
        "--vad-enabled", choices=["true", "false"], default=None,
        help="覆盖是否启用 VAD",
    )
    p.add_argument(
        "--vad-threshold", type=float, default=None,
        help="覆盖 VAD 阈值",
    )
    p.add_argument(
        "--vad-model", default=None,
        help="覆盖 VAD 模型路径",
    )
    p.add_argument(
        "--vad-min-speech-duration-ms", type=int, default=None,
        help="覆盖最短语音段毫秒",
    )
    p.add_argument(
        "--vad-min-silence-duration-ms", type=int, default=None,
        help="覆盖最短静音毫秒",
    )
    p.add_argument(
        "--vad-max-speech-duration-s", type=_vad_duration, default=None,
        help="覆盖最长语音段秒（必须大于或等于 0.0）",
    )
    p.add_argument(
        "--vad-speech-pad-ms", type=int, default=None,
        help="覆盖语音填充毫秒",
    )
    p.add_argument(
        "--vad-samples-overlap", type=float, default=None,
        help="覆盖 VAD 片段音频重叠时长（秒）",
    )
    p.add_argument(
        "--repair-enabled", choices=["true", "false"], default=None,
        help="覆盖是否启用 SRT 时间戳修复",
    )
    p.add_argument(
        "--repair-min-duration-ms", type=int, default=None,
        help="覆盖修复最小时长毫秒",
    )
    p.add_argument(
        "--repair-max-duration-ratio", type=float, default=None,
        help="覆盖修复最大比例",
    )
    p.add_argument(
        "--extra", help="透传给 whisper-cli 的原始额外参数（带引号字符串）",
    )
    p.add_argument(
        "--timeout", type=_nonnegative_int, default=0,
        help="整体超时秒数，覆盖 ffmpeg 预处理 + whisper-cli（0=不超时）",
    )
    p.add_argument("--log-file", help="同时把日志写入该文件")
    p.add_argument("--verbose", "-v", action="store_true", help="调试级日志")
    return p


def _setup_logging(verbose: bool, log_file: str | None) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def _param_overrides(args) -> dict:
    """Build a parameter dict that overrides settings loaded from JSON."""
    overrides: dict[str, dict] = {"vad": {}, "timestamp_repair": {}, "whisper_cli": {}}
    if args.vad_enabled is not None:
        overrides["vad"]["enabled"] = args.vad_enabled == "true"
    for key in ("threshold", "min_speech_duration_ms", "min_silence_duration_ms",
                "max_speech_duration_s", "speech_pad_ms", "samples_overlap"):
        val = getattr(args, f"vad_{key}")
        if val is not None:
            overrides["vad"][key] = val
    if args.vad_model is not None:
        overrides["vad"]["model"] = args.vad_model

    if args.repair_enabled is not None:
        overrides["timestamp_repair"]["enabled"] = args.repair_enabled == "true"
    for key in ("min_duration_ms", "max_duration_ratio"):
        val = getattr(args, f"repair_{key}")
        if val is not None:
            overrides["timestamp_repair"][key] = val

    for key in ("model", "language"):
        val = getattr(args, key)
        if val:
            overrides["whisper_cli"][key] = val
    if args.translate is not None:
        overrides["whisper_cli"]["translate"] = args.translate
    if args.no_gpu is not None:
        overrides["whisper_cli"]["no_gpu"] = args.no_gpu
    if args.format is not None:
        overrides["whisper_cli"]["output_format"] = args.format
    return overrides


def _deep_update(base: dict, override: dict) -> None:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_update(base[key], value)
        else:
            base[key] = value


def _load_params_snapshot(path: str | None) -> dict:
    if not path:
        return {}
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise errors.WhisperTranscribeError(f"无法读取任务参数快照: {exc}") from exc
    if not isinstance(payload, dict):
        raise errors.WhisperTranscribeError("任务参数快照根节点必须是对象")
    return payload


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose, args.log_file)
    log = logging.getLogger("whisper_transcribe")
    try:
        overrides = _load_params_snapshot(args.params_file)
        _deep_update(overrides, _param_overrides(args))
        out = transcribe(args, overrides=overrides)
        print(out)
        return errors.EXIT_OK
    except errors.ExecutableNotFound as e:
        log.error(str(e)); return errors.EXIT_NO_EXECUTABLE
    except errors.InputNotFound as e:
        log.error(str(e)); return errors.EXIT_NO_INPUT
    except errors.ModelNotFound as e:
        log.error(str(e)); return errors.EXIT_NO_MODEL
    except errors.VadModelNotFound as e:
        log.error(str(e)); return errors.EXIT_NO_VAD_MODEL
    except errors.FfmpegNotFound as e:
        log.error(str(e)); return errors.EXIT_NO_FFMPEG
    except errors.TranscribeTimeout as e:
        log.error(str(e)); return errors.EXIT_TIMEOUT
    except errors.TranscribeFailed as e:
        log.error(str(e)); return errors.EXIT_TRANSCRIBE_FAILED
    except errors.TranscribeStopped as e:
        log.error(str(e)); return errors.EXIT_STOPPED
    except errors.WhisperTranscribeError as e:
        log.error(str(e)); return errors.EXIT_OTHER
    except Exception as e:
        log.exception("未知错误: %s", e)
        return errors.EXIT_OTHER


if __name__ == "__main__":
    sys.exit(main())
