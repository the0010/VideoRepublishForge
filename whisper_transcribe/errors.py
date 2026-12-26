"""自定义异常与退出码。

退出码约定：
  0  成功（stdout 打印生成的输出文件路径）
  1  其他错误
  2  whisper-cli 可执行不存在
  3  输入音频不存在
  4  模型文件不存在
  5  VAD 模型不存在（VAD 开启时）
  6  ffmpeg 不存在/失败
  7  whisper-cli 非零退出或输出文件未生成
  8  超时
  9  转录被用户停止
"""


class WhisperTranscribeError(Exception):
    """所有本模块异常的基类。"""


class ExecutableNotFound(WhisperTranscribeError):
    pass


class InputNotFound(WhisperTranscribeError):
    pass


class ModelNotFound(WhisperTranscribeError):
    pass


class VadModelNotFound(WhisperTranscribeError):
    pass


class FfmpegNotFound(WhisperTranscribeError):
    pass


class TranscribeFailed(WhisperTranscribeError):
    pass


class VadNoSpeech(TranscribeFailed):
    """VAD 未检出语音；不能作为 GPU 故障回退。"""


class TranscribeTimeout(WhisperTranscribeError):
    pass


class TranscribeStopped(WhisperTranscribeError):
    pass


WINDOWS_PATH_TOO_LONG = 206
PATH_TOO_LONG_MESSAGE = (
    "Windows 路径过长，无法完成 Whisper 转录。"
    "请缩短输入文件名或选择更短的输出目录后重试。"
)


def raise_if_windows_path_too_long(
    exc: OSError,
    error_type: type[WhisperTranscribeError] = WhisperTranscribeError,
) -> None:
    """Map Windows ERROR_FILENAME_EXCED_RANGE while preserving its cause."""
    if getattr(exc, "winerror", None) == WINDOWS_PATH_TOO_LONG:
        raise error_type(PATH_TOO_LONG_MESSAGE) from exc


EXIT_OK = 0
EXIT_OTHER = 1
EXIT_NO_EXECUTABLE = 2
EXIT_NO_INPUT = 3
EXIT_NO_MODEL = 4
EXIT_NO_VAD_MODEL = 5
EXIT_NO_FFMPEG = 6
EXIT_TRANSCRIBE_FAILED = 7
EXIT_TIMEOUT = 8
EXIT_STOPPED = 9
