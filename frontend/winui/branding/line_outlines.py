r"""Line icon outlines for the WinUI front end (build-time helper, plain text, no binary output).

WinUI's IconElement cannot be subclassed (it has no accessible constructor), and PathIcon only fills. The 16 Qt line icons of
``gui/line_icons.py`` are strokes (24 x 24 grid, stroke 1.65, round caps and joins), so their OUTLINES - the area a stroke covers -
are what a PathIcon can fill. This module converts the SVG markup of those icons into path data, in two forms:

* ``stroke_data``  - the elements as one path string (rect/circle written as arcs); the 1:1 port, kept in Themes/Icons.xaml as
  ``VrfLine<Kind>Data`` and checked against gui/line_icons.py by tests/frontend_bridge/test_frontend_icons.py.
* ``outline_data`` - the stroked outline as filled path data (``VrfLine<Kind>Outline``), made with Qt's QPainterPathStroker (round
  cap/join, width 1.65) so it is the same shape Qt draws. Two 0.01 px squares at (0,0) and (24,24) keep the geometry bounds at the
  full 24 x 24 grid, so every icon is scaled the same way when a PathIcon fits it to its box.

    .\.venv\Scripts\python.exe frontend\winui\branding\line_outlines.py --check     # Icons.xaml matches gui/line_icons.py
    .\.venv\Scripts\python.exe frontend\winui\branding\line_outlines.py --write     # regenerate the generated section of Icons.xaml
    .\.venv\Scripts\python.exe frontend\winui\branding\line_outlines.py --verify    # raster-compare stroke and outline (needs Qt)

Only the outline functions, ``--check``, ``--write`` and ``--verify`` import PyQt5; ``stroke_data`` is pure Python.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
LINE_ICONS_SOURCE = REPO_ROOT / "gui" / "line_icons.py"
ICONS_XAML = REPO_ROOT / "frontend" / "winui" / "VideoRepublishForge.Frontend" / "Themes" / "Icons.xaml"
STROKE_WIDTH = 1.65
GRID = 24.0
BEGIN_MARK = "<!-- BEGIN GENERATED LINE ICONS (frontend/winui/branding/line_outlines.py, run with the write option) -->"
END_MARK = "<!-- END GENERATED LINE ICONS -->"

_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"


def read_icons(source: Path = LINE_ICONS_SOURCE) -> list[tuple[str, str]]:
    """``(NAME, svg markup)`` of every ``NAME = '<...>'`` member of ``LineIcon`` in gui/line_icons.py, in source order."""
    text = source.read_text(encoding="utf-8")
    return re.findall(r"^    ([A-Z]+) = '(.*)'$", text, re.M)


def _fmt(value: float) -> str:
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _attributes(tag: str) -> dict[str, str]:
    return dict(re.findall(r'(\w+)="([^"]*)"', tag))


def stroke_data(markup: str) -> str:
    """The icon's SVG elements as one path string; rect and circle become arcs. A leading relative ``m`` is made an absolute ``M``."""
    parts: list[str] = []
    f = _fmt
    for match in re.finditer(r"<(path|rect|circle)\b([^>]*)/>", markup):
        kind, attrs = match.group(1), _attributes(match.group(2))
        if kind == "path":
            parts.append(attrs["d"])
        elif kind == "rect":
            x, y, w, h = (float(attrs[key]) for key in ("x", "y", "width", "height"))
            r = float(attrs.get("rx", "0"))
            parts.append(
                f"M{f(x + r)} {f(y)}H{f(x + w - r)}A{f(r)} {f(r)} 0 0 1 {f(x + w)} {f(y + r)}V{f(y + h - r)}"
                f"A{f(r)} {f(r)} 0 0 1 {f(x + w - r)} {f(y + h)}H{f(x + r)}A{f(r)} {f(r)} 0 0 1 {f(x)} {f(y + h - r)}"
                f"V{f(y + r)}A{f(r)} {f(r)} 0 0 1 {f(x + r)} {f(y)}Z")
        else:
            cx, cy, r = (float(attrs[key]) for key in ("cx", "cy", "r"))
            parts.append(f"M{f(cx - r)} {f(cy)}A{f(r)} {f(r)} 0 1 0 {f(cx + r)} {f(cy)}A{f(r)} {f(r)} 0 1 0 {f(cx - r)} {f(cy)}Z")
    data = " ".join(parts)
    # A relative first move means the same as an absolute one, but the pairs after it are relative line-tos: write that out.
    lead = re.match(rf"m\s*({_NUMBER})[\s,]*({_NUMBER})(.*)$", data, re.S)
    if lead:
        rest = lead.group(3)
        data = f"M{lead.group(1)} {lead.group(2)}" + (f"l{rest}" if rest else "")
    return data


# ---- SVG path -> QPainterPath (only what the 16 icons use: M L H V C A Z, absolute and relative) --------------------------------

def _tokens(data: str) -> list[str]:
    return re.findall(rf"[MmLlHhVvCcAaZz]|{_NUMBER}", data)


def _arc_to_center(x1, y1, rx, ry, phi_deg, large, sweep, x2, y2):
    """SVG endpoint arc parameters to (cx, cy, rx, ry, theta1_deg, delta_deg), SVG spec F.6.5 (phi is 0 for every icon)."""
    phi = math.radians(phi_deg)
    cos_phi, sin_phi = math.cos(phi), math.sin(phi)
    dx, dy = (x1 - x2) / 2, (y1 - y2) / 2
    x1p = cos_phi * dx + sin_phi * dy
    y1p = -sin_phi * dx + cos_phi * dy
    rx, ry = abs(rx), abs(ry)
    lam = (x1p ** 2) / (rx ** 2) + (y1p ** 2) / (ry ** 2)
    if lam > 1:
        scale = math.sqrt(lam)
        rx, ry = rx * scale, ry * scale
    numerator = rx ** 2 * ry ** 2 - rx ** 2 * y1p ** 2 - ry ** 2 * x1p ** 2
    denominator = rx ** 2 * y1p ** 2 + ry ** 2 * x1p ** 2
    coefficient = math.sqrt(max(0.0, numerator / denominator)) if denominator else 0.0
    if large == sweep:
        coefficient = -coefficient
    cxp = coefficient * rx * y1p / ry
    cyp = -coefficient * ry * x1p / rx
    cx = cos_phi * cxp - sin_phi * cyp + (x1 + x2) / 2
    cy = sin_phi * cxp + cos_phi * cyp + (y1 + y2) / 2

    def angle(ux, uy, vx, vy):
        return math.degrees(math.atan2(ux * vy - uy * vx, ux * vx + uy * vy))

    theta1 = angle(1, 0, (x1p - cxp) / rx, (y1p - cyp) / ry)
    delta = angle((x1p - cxp) / rx, (y1p - cyp) / ry, (-x1p - cxp) / rx, (-y1p - cyp) / ry)
    if not sweep and delta > 0:
        delta -= 360
    elif sweep and delta < 0:
        delta += 360
    return cx, cy, rx, ry, theta1, delta


def parse_path(data: str):
    """Segments in absolute coordinates: ('M',x,y) ('L',x,y) ('C',x1,y1,x2,y2,x,y) ('A',x0,y0,rx,ry,phi,large,sweep,x,y) ('Z',)."""
    tokens = _tokens(data)
    index = 0
    segments: list[tuple] = []
    cx = cy = sx = sy = 0.0
    command = ""
    first = True

    def number() -> float:
        nonlocal index
        value = float(tokens[index])
        index += 1
        return value

    while index < len(tokens):
        token = tokens[index]
        if re.fullmatch(r"[A-Za-z]", token):
            command = token
            index += 1
            if command in "Zz":
                segments.append(("Z",))
                cx, cy = sx, sy
                continue
        rel = command.islower()
        op = command.upper()
        if op == "M":
            x, y = number(), number()
            if rel and not first:
                x, y = cx + x, cy + y
            cx, cy = x, y
            sx, sy = x, y
            segments.append(("M", x, y))
            command = "l" if rel else "L"   # further pairs after a move are line-tos
        elif op == "L":
            x, y = number(), number()
            if rel:
                x, y = cx + x, cy + y
            segments.append(("L", x, y))
            cx, cy = x, y
        elif op == "H":
            x = number()
            x = cx + x if rel else x
            segments.append(("L", x, cy))
            cx = x
        elif op == "V":
            y = number()
            y = cy + y if rel else y
            segments.append(("L", cx, y))
            cy = y
        elif op == "C":
            values = [number() for _ in range(6)]
            if rel:
                values = [v + (cx if i % 2 == 0 else cy) for i, v in enumerate(values)]
            segments.append(("C", *values))
            cx, cy = values[4], values[5]
        elif op == "A":
            rx, ry, phi, large, sweep, x, y = (number() for _ in range(7))
            if rel:
                x, y = cx + x, cy + y
            segments.append(("A", cx, cy, rx, ry, phi, int(large), int(sweep), x, y))
            cx, cy = x, y
        first = False
    return segments


def to_qpath(segments):
    from PyQt5.QtGui import QPainterPath

    path = QPainterPath()
    for segment in segments:
        kind = segment[0]
        if kind == "M":
            path.moveTo(segment[1], segment[2])
        elif kind == "L":
            path.lineTo(segment[1], segment[2])
        elif kind == "C":
            path.cubicTo(*segment[1:7])
        elif kind == "A":
            _, x1, y1, rx, ry, phi, large, sweep, x2, y2 = segment
            if rx == 0 or ry == 0 or (x1 == x2 and y1 == y2):
                path.lineTo(x2, y2)
                continue
            centre_x, centre_y, rx, ry, theta, delta = _arc_to_center(x1, y1, rx, ry, phi, large, sweep, x2, y2)
            # QPainterPath.arcTo measures angles counter-clockwise with y up; SVG angles run clockwise with y down.
            path.arcTo(centre_x - rx, centre_y - ry, 2 * rx, 2 * ry, -theta, -delta)
        elif kind == "Z":
            path.closeSubpath()
    return path


def stroked_outline(markup: str):
    """The filled area of the icon's stroke (round caps and joins, STROKE_WIDTH), as a QPainterPath."""
    from PyQt5.QtCore import Qt
    from PyQt5.QtGui import QPainterPathStroker

    stroker = QPainterPathStroker()
    stroker.setWidth(STROKE_WIDTH)
    stroker.setCapStyle(Qt.RoundCap)
    stroker.setJoinStyle(Qt.RoundJoin)
    stroker.setCurveThreshold(0.02)
    outline = stroker.createStroke(to_qpath(parse_path(stroke_data(markup))))
    outline.setFillRule(Qt.WindingFill)
    return outline


def outline_data(markup: str) -> str:
    """Filled path data (non-zero fill, F1) of an icon's stroke, plus two corner dots that pin the bounds to the 24 grid."""
    outline = stroked_outline(markup)
    out = ["F1"]
    count = outline.elementCount()
    index = 0
    open_figure = False
    while index < count:
        element = outline.elementAt(index)
        if element.type == 0:        # MoveToElement: starts a figure (the previous one is closed first)
            if open_figure:
                out.append("Z")
            out.append(f"M{_fmt(element.x)} {_fmt(element.y)}")
            open_figure = True
            index += 1
        elif element.type == 1:      # LineToElement
            out.append(f"L{_fmt(element.x)} {_fmt(element.y)}")
            index += 1
        elif element.type == 2:      # CurveToElement: the next two elements are the second control point and the end point
            c2, end = outline.elementAt(index + 1), outline.elementAt(index + 2)
            out.append(f"C{_fmt(element.x)} {_fmt(element.y)} {_fmt(c2.x)} {_fmt(c2.y)} {_fmt(end.x)} {_fmt(end.y)}")
            index += 3
        else:
            index += 1
    if open_figure:
        out.append("Z")
    out.append("M0 0H.01V.01H0ZM23.99 23.99H24V24H23.99Z")
    return " ".join(out)


def xaml_section(icons: list[tuple[str, str]], with_outlines: bool = True) -> str:
    lines: list[str] = [BEGIN_MARK]
    for name, markup in icons:
        lines.append(f'    <x:String x:Key="VrfLine{name.title()}Data">{stroke_data(markup)}</x:String>')
    if with_outlines:
        for name, markup in icons:
            lines.append(f'    <x:String x:Key="VrfLine{name.title()}Outline">{outline_data(markup)}</x:String>')
    lines.append("    " + END_MARK)
    return "\n".join(lines)


def _qt() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtGui import QGuiApplication

    if QGuiApplication.instance() is None:
        _qt.app = QGuiApplication(sys.argv[:1])  # type: ignore[attr-defined]


def verify() -> int:
    """Rasterises each icon twice (Qt SVG rendering as the Qt front end draws it, and the outline filled) and reports differing pixels."""
    _qt()
    from PyQt5.QtCore import QByteArray, QRectF, Qt
    from PyQt5.QtGui import QColor, QImage, QPainter
    from PyQt5.QtSvg import QSvgRenderer

    worst = 0
    for name, markup in read_icons():
        size = 96
        scale = size / GRID
        reference = QImage(size, size, QImage.Format_ARGB32)
        candidate = QImage(size, size, QImage.Format_ARGB32)
        for image, draw_stroke in ((reference, True), (candidate, False)):
            image.fill(QColor(255, 255, 255))
            painter = QPainter(image)
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.scale(scale, scale)
            if draw_stroke:
                # The Qt front end's own rendering: the SVG exactly as gui/line_icons.py wraps it.
                svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#000000" '
                       'stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">' + markup + '</svg>')
                painter.scale(1 / scale, 1 / scale)
                QSvgRenderer(QByteArray(svg.encode("utf-8"))).render(painter, QRectF(0, 0, size, size))
            else:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(0, 0, 0))
                painter.drawPath(stroked_outline(markup))
            painter.end()
        differing = sum(
            1 for y in range(size) for x in range(size)
            if abs(QColor(reference.pixel(x, y)).red() - QColor(candidate.pixel(x, y)).red()) > 64)
        worst = max(worst, differing)
        print(f"{name:10s} pixels differing by more than 25 percent: {differing}")
    return 0 if worst < 40 else 1


def replace_section(text: str, section: str) -> str:
    start = text.index(BEGIN_MARK)
    end = text.index(END_MARK) + len(END_MARK)
    return text[:start] + section.lstrip() + text[end:]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or check the line icon data in Themes/Icons.xaml.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--write", action="store_true", help="regenerate the generated section of Icons.xaml")
    group.add_argument("--check", action="store_true", help="exit 1 when Icons.xaml differs from what --write would produce")
    group.add_argument("--verify", action="store_true", help="raster-compare the Qt strokes with the outlines")
    options = parser.parse_args(argv)
    if options.verify:
        return verify()
    _qt()
    current = ICONS_XAML.read_text(encoding="utf-8")
    expected = replace_section(current, xaml_section(read_icons()))
    if options.check:
        if expected != current:
            print("Icons.xaml is out of date: run line_outlines.py --write", file=sys.stderr)
            return 1
        return 0
    ICONS_XAML.write_text(expected, encoding="utf-8", newline="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
