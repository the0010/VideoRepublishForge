"""根入口 shim，使模块可如此调用：

    python whisper_transcribe.py --input a.wav --model m.bin --output o.srt

委托给 whisper_transcribe/ 包。除 `core.redaction`（纯函数、只依赖标准库、无副作用，
脱敏实现全仓唯一一处）外不 import 宿主程序任何模块，与宿主无共享状态。

注意：包目录 whisper_transcribe/ 与本文件 whisper_transcribe.py 同名共存无冲突——
`import whisper_transcribe` 时 Python 优先选中包目录；而本文件以 __main__ 直接运行，
不经过 import 解析。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from whisper_transcribe.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
