"""独立 whisper.cpp (whisper-cli) 命令行转录模块。

与宿主程序完全隔离：无共享全局状态、无直接函数调用、无对宿主模块的 import。
主程序仅通过子进程集成：

    python whisper_transcribe.py --input a.wav --model m.bin --output o.srt

VAD 默认值、路径解析、输出格式等均可在命令行参数或环境变量中覆盖。
"""

__version__ = "1.0.0"
