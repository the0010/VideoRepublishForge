r"""Builds the WinUI application icon (a multi-size .ico) from the product SVG at build time.

The icon is a build product, never a source file: binary files are not committed or released
(AGENTS.md "仓库与发布"). ``frontend/winui/build.ps1`` runs this script with the project venv before MSBuild and
passes the result as ``-p:VrfAppIcon=<path>``. The default input is ``APP_ICON_PATH`` (resources/branding/
videorepublishforge.svg), the default output ``FRONTEND_WINUI_APP_ICON_PATH`` below ``local_data/build/winui/``
(both from ``subforge_app/local_data_paths.py``; paths are never worked out here).

    .\.venv\Scripts\python.exe frontend\winui\branding\make_icon.py

Rendering uses QtSvg from the project's PyQt5, offscreen. Every size is its own PNG image inside the ICO container
(PNG-in-ICO, supported by Windows Vista and later), so no size is scaled from another. Exit codes: 0 written,
2 input missing or not renderable, 3 the output could not be written.
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
from pathlib import Path

#: Sizes shown by Explorer, the title bar, the taskbar and Alt+Tab at 100 % to 250 % scaling.
ICON_SIZES: tuple[int, ...] = (16, 20, 24, 32, 40, 48, 64, 256)

_ICO_TYPE_ICON = 1
_HEADER = struct.Struct("<HHH")
_ENTRY = struct.Struct("<BBBBHHII")


def build_ico(images: list[tuple[int, bytes]]) -> bytes:
    """Container for ``(size, png_bytes)`` pairs. Size 256 is stored as 0, as the format requires."""
    if not images:
        raise ValueError("an icon needs at least one image")
    for size, _ in images:
        if not 1 <= size <= 256:
            raise ValueError(f"icon size out of range: {size}")
    offset = _HEADER.size + _ENTRY.size * len(images)
    directory = bytearray(_HEADER.pack(0, _ICO_TYPE_ICON, len(images)))
    payload = bytearray()
    for size, png in images:
        edge = 0 if size == 256 else size
        directory += _ENTRY.pack(edge, edge, 0, 0, 1, 32, len(png), offset + len(payload))
        payload += png
    return bytes(directory) + bytes(payload)


def render_pngs(svg_path: Path, sizes: tuple[int, ...] = ICON_SIZES) -> list[tuple[int, bytes]]:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
    from PyQt5.QtGui import QColor, QGuiApplication, QImage, QPainter
    from PyQt5.QtSvg import QSvgRenderer

    _app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])  # noqa: F841 - keeps Qt initialised
    renderer = QSvgRenderer(str(svg_path))
    if not renderer.isValid():
        raise ValueError(f"not a renderable SVG: {svg_path}")
    result: list[tuple[int, bytes]] = []
    for size in sizes:
        image = QImage(size, size, QImage.Format_ARGB32)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        renderer.render(painter, QRectF(0, 0, size, size))
        painter.end()
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.WriteOnly)
        if not image.save(buffer, "PNG"):
            raise ValueError(f"PNG encoding failed at {size}px")
        buffer.close()
        result.append((size, bytes(data)))
    return result


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(repo_root))
    from subforge_app.local_data_paths import APP_ICON_PATH, FRONTEND_WINUI_APP_ICON_PATH

    parser = argparse.ArgumentParser(description="Render the product SVG into a multi-size .ico (build product).")
    parser.add_argument("--source", type=Path, default=APP_ICON_PATH, help="SVG to render")
    parser.add_argument("--output", type=Path, default=FRONTEND_WINUI_APP_ICON_PATH, help=".ico to write")
    options = parser.parse_args(argv)

    if not options.source.is_file():
        print(f"ERROR: icon source not found: {options.source}", file=sys.stderr)
        return 2
    try:
        ico = build_ico(render_pngs(options.source))
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    try:
        options.output.parent.mkdir(parents=True, exist_ok=True)
        temporary = options.output.with_name(options.output.name + ".tmp")
        temporary.write_bytes(ico)
        os.replace(temporary, options.output)
    except OSError as error:
        print(f"ERROR: cannot write {options.output}: {error}", file=sys.stderr)
        return 3
    print(options.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
