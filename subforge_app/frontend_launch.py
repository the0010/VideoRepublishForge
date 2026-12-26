"""Early, GUI-free frontend selection for the single supported entry point.

``--frontend winui`` (the default since 2026-11-02) starts the QtCore-only WinUI host against the
user's real data; ``--frontend winui --synthetic`` is the in-memory synthetic experiment that never
runs production start-up maintenance or opens settings, sessions, components or credentials.
``--frontend qt`` is the deprecated, frozen Qt window (it prints a notice) and leaves ``sys.argv`` to Qt.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence


def parse_frontend_arguments(arguments: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="VideoRepublishForge（默认 WinUI；--frontend qt 使用已废弃的 Qt 前端）",
    )
    parser.add_argument("--frontend", choices=("qt", "winui"), default="winui")
    parser.add_argument("--synthetic", action="store_true",
                        help="仅 WinUI：使用内存合成数据，不读取真实配置与文件")
    parser.add_argument("--winui-executable", type=Path,
                        help="仅 WinUI：已构建的 VideoRepublishForge.Frontend.exe 完整路径")
    options, remaining = parser.parse_known_args(list(arguments))
    options.remaining = remaining
    if options.frontend == "winui":
        if remaining:
            parser.error(f"WinUI 不支持参数：{' '.join(remaining)}")
    elif options.synthetic or options.winui_executable is not None:
        parser.error("--synthetic 和 --winui-executable 仅适用于 WinUI 前端（不能与 --frontend qt 同用）。")
    return options


def dispatch_frontend(arguments: Sequence[str]) -> int | None:
    """Return None for Qt, or run the WinUI host (the default) before Qt Widgets imports."""
    options = parse_frontend_arguments(arguments)
    if options.frontend == "qt":
        print("提示：Qt 前端已于 2026-11-02 归档并列为废弃，仅为兼容保留、不再开发；请改用默认的 WinUI 前端。",
              file=sys.stderr)
        # QApplication must not consume the frontend selector as a Qt option.
        sys.argv[:] = [sys.argv[0], *options.remaining]
        return None

    from subforge_app.frontend_bridge import host_process

    if options.synthetic:
        return host_process.run_synthetic_host(executable=options.winui_executable)
    return host_process.run_production_host(executable=options.winui_executable)
