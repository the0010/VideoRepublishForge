"""Reproducible screenshot entry for the WinUI front end (manual; not collected by pytest).

It launches the front end on SYNTHETIC data only, drives it through UI Automation (UIA) and writes PNG
screenshots plus a ``manifest.json`` below ``local_data/temp/ui-reference/winui/<stamp>/``. Nothing is
written anywhere else, nothing is committed, and no real configuration, credential, component or user
file is read: the host side is ``main.py --frontend winui --synthetic`` (in-memory service) or, with
``--launch direct``, the EXE on its own without any host (the in-process prototype).

    .\\.venv\\Scripts\\python.exe tests\\frontend_bridge\\visual_fixture.py --dry-run
    .\\.venv\\Scripts\\python.exe tests\\frontend_bridge\\visual_fixture.py --exe <path to a built Frontend.exe>

The matrix is window size x theme x page (``--sizes`` 800x620,1200x850; ``--themes`` light,dark; every
navigation page). Use it before and after each UI stage and compare the two folders.

What it can and cannot show (be honest about it when reading the images):

* Only the pages the synthetic host serves are real pages: translation (host workspace) and settings.
  Speech / online video / submission / terms / components are the synthetic placeholder page there. The
  production pages need a real-mode launch with injected test doubles; that launcher does not exist yet,
  so ``--backgrounds on`` (needs a real-mode settings document) is rejected instead of being faked.
* ``PrintWindow`` captures the window contents, not the desktop: Acrylic shows as its fallback and
  nothing behind the window is visible. Run on a desktop session that is not locked.
* The window size is the CLIENT size in logical units at the monitor's current DPI. Other DPI scales
  (125 / 150 / 200 %) need that scale set in Windows before the run.
* While a real VideoRepublishForge instance is running the host mode refuses to start (the single
  instance guard would otherwise activate the user's real window). Close it, or use ``--launch direct``
  with ``--exe`` pointing at a build that is NOT the running one.

Besides the images the manifest lists, per shot, visible buttons that stick out of the window (UIA
bounds), which is the automatic check for "nothing is clipped at 800 x 620".
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import dataclasses
import json
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

DEFAULT_SIZES = ((800, 620), (1200, 850))
DEFAULT_THEMES = ("light", "dark")
DEFAULT_BACKGROUNDS = ("off",)
ALL_BACKGROUNDS = ("off", "on")
#: (page key, navigation label as UI Automation sees it). Order is the navigation order.
PAGES = (
    ("translation", "翻译"),
    ("speech", "语音转字幕"),
    ("online", "在线视频"),
    ("submission", "视频投稿"),
    ("terms", "术语"),
    ("components", "组件"),
    ("settings", "设置"),
)
THEME_LABELS = {"light": "浅色", "dark": "深色"}
WINDOW_TITLE_PART = "VideoRepublishForge"
OUTPUT_PARTS = ("ui-reference", "winui")


class FixtureError(RuntimeError):
    """A refused or failed fixture run (the message is shown to the user as is)."""


@dataclasses.dataclass(frozen=True)
class Shot:
    page: str
    label: str
    width: int
    height: int
    theme: str
    background: str

    @property
    def filename(self) -> str:
        return f"{self.page}_{self.width}x{self.height}_{self.theme}_bg-{self.background}.png"


# ---- pure planning helpers (unit tested; no window, no process) -------------------------------------------------------

def output_root() -> Path:
    """The only place screenshots may be written: ``local_data/temp/ui-reference/winui``."""
    from subforge_app.local_data_paths import TEMP_DIR

    return Path(TEMP_DIR).joinpath(*OUTPUT_PARTS)


def resolve_output_dir(requested: Path | None, stamp: str) -> Path:
    """``<root>/<stamp>`` by default; an explicit directory must be inside the output root."""
    root = output_root().resolve()
    target = (requested if requested is not None else root / stamp).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise FixtureError(f"输出目录必须位于 {root} 之内，收到：{target}") from None
    return target


def parse_sizes(text: str) -> tuple[tuple[int, int], ...]:
    sizes: list[tuple[int, int]] = []
    for part in (item.strip().lower() for item in text.split(",") if item.strip()):
        width_text, separator, height_text = part.partition("x")
        if not separator or not width_text.isdigit() or not height_text.isdigit():
            raise FixtureError(f"窗口尺寸应写作 800x620，收到：{part!r}")
        width, height = int(width_text), int(height_text)
        if width < 800 or height < 620:
            raise FixtureError(f"窗口客户区不得小于 800x620（产品最小尺寸），收到：{part}")
        sizes.append((width, height))
    if not sizes:
        raise FixtureError("至少需要一个窗口尺寸。")
    return tuple(dict.fromkeys(sizes))


def parse_choices(text: str, allowed: tuple[str, ...], what: str) -> tuple[str, ...]:
    values = tuple(dict.fromkeys(item.strip().lower() for item in text.split(",") if item.strip()))
    unknown = [value for value in values if value not in allowed]
    if not values or unknown:
        raise FixtureError(f"{what}只能取 {','.join(allowed)}，收到：{text!r}")
    return values


def build_matrix(
    sizes: tuple[tuple[int, int], ...] = DEFAULT_SIZES,
    themes: tuple[str, ...] = DEFAULT_THEMES,
    backgrounds: tuple[str, ...] = DEFAULT_BACKGROUNDS,
    pages: tuple[tuple[str, str], ...] = PAGES,
) -> list[Shot]:
    """Every combination, ordered theme > background > size > page so a theme change happens as rarely as possible."""
    return [
        Shot(page, label, width, height, theme, background)
        for theme in themes
        for background in backgrounds
        for width, height in sizes
        for page, label in pages
    ]


def require_reachable(backgrounds: tuple[str, ...]) -> None:
    if "on" in backgrounds:
        raise FixtureError(
            "背景开启（图片/Acrylic）需要真实模式的设置文档，合成宿主不提供；"
            "待有注入替身的真实模式启动器后再开放。现在只支持 --backgrounds off。")


# ---- Windows plumbing (only used by a real run) -------------------------------------------------------------------------

def another_instance_running() -> bool:
    """True when a VideoRepublishForge desktop instance owns the single-instance key (nothing is signalled)."""
    from PyQt5.QtCore import QSharedMemory

    from subforge_app.single_instance import DEFAULT_INSTANCE_NAME

    probe = QSharedMemory(DEFAULT_INSTANCE_NAME)
    if probe.attach():
        probe.detach()
        return True
    return False


def _user32():
    user32 = ctypes.windll.user32
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.GetDpiForWindow.restype = wintypes.UINT
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    return user32


def _descendant_pids(root_pid: int) -> set[int]:
    """The process and everything it started, from a Toolhelp snapshot (parent links only; pids are not reused here)."""

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    parents: dict[int, int] = {}
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(ProcessEntry)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    found = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, parent in parents.items():
            if parent in found and pid not in found:
                found.add(pid)
                changed = True
    return found


def find_window(root_pid: int, timeout: float) -> int:
    """The visible top-level window of the launched process tree whose title names the product."""
    user32 = _user32()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pids = _descendant_pids(root_pid)
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(hwnd, _lparam):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value in pids and user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4):  # GW_OWNER
                title = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, title, 256)
                if WINDOW_TITLE_PART in title.value:
                    found.append(int(hwnd))
            return True

        user32.EnumWindows(visit, 0)
        if found:
            return found[0]
        time.sleep(0.4)
    raise FixtureError(f"{timeout:.0f} 秒内没有出现 {WINDOW_TITLE_PART} 窗口。")


def set_client_size(hwnd: int, logical_width: int, logical_height: int) -> tuple[int, int, float]:
    """Resize so the CLIENT area is the given logical size at the window's DPI. Returns (client w, client h, scale)."""
    user32 = _user32()
    scale = (user32.GetDpiForWindow(hwnd) or 96) / 96
    want_w, want_h = round(logical_width * scale), round(logical_height * scale)
    client = wintypes.RECT()
    outer = wintypes.RECT()
    for _ in range(4):
        user32.GetClientRect(hwnd, ctypes.byref(client))
        user32.GetWindowRect(hwnd, ctypes.byref(outer))
        delta_w, delta_h = want_w - client.right, want_h - client.bottom
        if delta_w == 0 and delta_h == 0:
            break
        # SWP_NOZORDER | SWP_NOACTIVATE
        user32.SetWindowPos(hwnd, None, outer.left, outer.top, outer.right - outer.left + delta_w, outer.bottom - outer.top + delta_h, 0x4 | 0x10)
        time.sleep(0.35)
    user32.GetClientRect(hwnd, ctypes.byref(client))
    return client.right, client.bottom, scale


def capture_window(hwnd: int, path: Path) -> tuple[int, int]:
    """Save the whole window (frame included) as PNG with PrintWindow(PW_RENDERFULLCONTENT)."""
    from PyQt5.QtGui import QImage

    user32 = _user32()
    gdi32 = ctypes.windll.gdi32
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]

    class BitmapInfoHeader(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width, height = rect.right - rect.left, rect.bottom - rect.top
    window_dc = user32.GetWindowDC(hwnd)
    memory_dc = gdi32.CreateCompatibleDC(window_dc)
    bitmap = gdi32.CreateCompatibleBitmap(window_dc, width, height)
    previous = gdi32.SelectObject(memory_dc, bitmap)
    try:
        if not user32.PrintWindow(hwnd, memory_dc, 2):  # PW_RENDERFULLCONTENT
            raise FixtureError("PrintWindow 失败：窗口可能被最小化，或会话已锁定。")
        header = BitmapInfoHeader()
        header.biSize = ctypes.sizeof(BitmapInfoHeader)
        header.biWidth, header.biHeight, header.biPlanes, header.biBitCount = width, -height, 1, 32  # top-down BGRA
        buffer = ctypes.create_string_buffer(width * height * 4)
        if not gdi32.GetDIBits(memory_dc, bitmap, 0, height, buffer, ctypes.byref(header), 0):
            raise FixtureError("GetDIBits 失败。")
        image = QImage(buffer, width, height, width * 4, QImage.Format_RGB32).copy()
    finally:
        gdi32.SelectObject(memory_dc, previous)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(hwnd, window_dc)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not image.save(str(path), "PNG"):
        raise FixtureError(f"无法写入截图：{path}")
    return width, height


_UIA_PRELUDE = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$AE = [System.Windows.Automation.AutomationElement]
$root = $AE::FromHandle([IntPtr]%HWND%)
function FindName($name) {
  $c = New-Object System.Windows.Automation.PropertyCondition($AE::NameProperty, $name)
  return $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c)
}
function FindTyped($name, $type) {
  $c = New-Object System.Windows.Automation.AndCondition(
    (New-Object System.Windows.Automation.PropertyCondition($AE::NameProperty, $name)),
    (New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, $type)))
  return $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c)
}
function Activate($el) {
  $p = $null
  if ($el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$p)) { $p.Select(); return }
  if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$p)) { $p.Invoke(); return }
  throw 'element has no select or invoke pattern'
}
"""

_UIA_SELECT_PAGE = r"""
$el = FindName '%LABEL%'
if ($null -eq $el) { Write-Output 'missing'; exit 0 }
Activate $el
Write-Output 'ok'
"""

_UIA_SET_THEME = r"""
$box = $null
foreach ($name in @('应用主题', '主题')) { $box = FindTyped $name ([System.Windows.Automation.ControlType]::ComboBox); if ($null -ne $box) { break } }
if ($null -eq $box) { Write-Output 'missing'; exit 0 }
$p = $box.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern)
$p.Expand(); Start-Sleep -Milliseconds 400
$item = FindTyped '%THEME%' ([System.Windows.Automation.ControlType]::ListItem)
if ($null -eq $item) { $p.Collapse(); Write-Output 'missing-item'; exit 0 }
Activate $item
Start-Sleep -Milliseconds 300
$submit = FindTyped '提交主题设置' ([System.Windows.Automation.ControlType]::Button)
if ($null -ne $submit -and $submit.Current.IsEnabled) { Activate $submit; Start-Sleep -Milliseconds 500 }
Write-Output 'ok'
"""

_UIA_CLIPPED = r"""
$rootRect = $root.Current.BoundingRectangle
$c = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button)
$out = @()
foreach ($el in $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $c)) {
  if ($el.Current.IsOffscreen) { continue }
  $r = $el.Current.BoundingRectangle
  if ($r.IsEmpty -or $r.Width -le 0) { continue }
  if ($r.Left -lt $rootRect.Left - 1 -or $r.Top -lt $rootRect.Top - 1 -or $r.Right -gt $rootRect.Right + 1 -or $r.Bottom -gt $rootRect.Bottom + 1) {
    $out += [pscustomobject]@{ name = $el.Current.Name; left = [int]$r.Left; top = [int]$r.Top; right = [int]$r.Right; bottom = [int]$r.Bottom }
  }
}
ConvertTo-Json -InputObject @($out) -Compress
"""


def run_uia(hwnd: int, body: str, **values: str) -> str:
    """Run a UI Automation script in Windows PowerShell (script on stdin, so no execution-policy file is involved)."""
    script = _UIA_PRELUDE.replace("%HWND%", str(hwnd)) + body
    for key, value in values.items():
        script = script.replace(f"%{key.upper()}%", value.replace("'", "''"))
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "-"],
        input=script.encode("utf-8"), capture_output=True, timeout=60, check=False)
    if result.returncode:
        raise FixtureError("UI Automation 失败：" + result.stderr.decode("utf-8", "replace").strip()[:300])
    return result.stdout.decode("utf-8", "replace").strip()


def select_page(hwnd: int, label: str) -> bool:
    return run_uia(hwnd, _UIA_SELECT_PAGE, label=label) == "ok"


def apply_theme(hwnd: int, theme: str) -> str:
    """Open the settings page and choose the theme (works for the host settings page and the prototype one)."""
    if not select_page(hwnd, "设置"):
        return "settings-page-not-found"
    time.sleep(0.8)
    return run_uia(hwnd, _UIA_SET_THEME, theme=THEME_LABELS[theme])


def clipped_buttons(hwnd: int) -> list[dict]:
    text = run_uia(hwnd, _UIA_CLIPPED)
    return json.loads(text) if text else []


def launch(options: argparse.Namespace, executable: Path) -> subprocess.Popen:
    if options.launch == "direct":
        command = [str(executable)]
    else:
        command = [sys.executable, str(ROOT / "main.py"), "--frontend", "winui", "--synthetic", "--winui-executable", str(executable)]
    return subprocess.Popen(command, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def kill_owned_tree(process: subprocess.Popen) -> None:
    """Stop only the process this script started (and its own children)."""
    if process.poll() is None:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=20)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()


def run(options: argparse.Namespace) -> int:
    sizes = parse_sizes(options.sizes)
    themes = parse_choices(options.themes, DEFAULT_THEMES, "--themes")
    backgrounds = parse_choices(options.backgrounds, ALL_BACKGROUNDS, "--backgrounds")
    require_reachable(backgrounds)
    shots = build_matrix(sizes, themes, backgrounds)
    out_dir = resolve_output_dir(options.out, time.strftime("%Y%m%d-%H%M%S"))
    if options.dry_run:
        print(json.dumps({"output": str(out_dir), "count": len(shots), "files": [shot.filename for shot in shots]}, ensure_ascii=False, indent=2))
        return 0

    from subforge_app.local_data_paths import frontend_winui_development_executable

    executable = (options.exe or frontend_winui_development_executable(options.configuration)).resolve()
    if executable.suffix.lower() != ".exe" or not executable.is_file():
        raise FixtureError(f"找不到前端程序：{executable}（先运行 frontend\\winui\\build.ps1 -Task Build，或用 --exe 指定）。")
    if options.launch == "host" and another_instance_running():
        raise FixtureError("已有 VideoRepublishForge 实例在运行：为避免唤醒你的真实窗口，不启动合成宿主。"
                           "请先关闭它，或改用 --launch direct 并用 --exe 指向另一份构建。")
    try:  # per-monitor DPI v2, so window and client rectangles are physical pixels
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        pass
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest: dict = {"executable": str(executable), "launch": options.launch, "shots": [], "notes": []}
    process = launch(options, executable)
    try:
        hwnd = find_window(process.pid, options.startup_timeout)
        time.sleep(1.5)
        current_theme = None
        for shot in shots:
            if shot.theme != current_theme:
                result = apply_theme(hwnd, shot.theme)
                manifest["notes"].append({"theme": shot.theme, "result": result})
                current_theme = shot.theme
            width, height, scale = set_client_size(hwnd, shot.width, shot.height)
            found = select_page(hwnd, shot.label)
            time.sleep(options.settle)
            entry = {"file": shot.filename, "page": shot.page, "theme": shot.theme, "background": shot.background,
                     "client_physical": [width, height], "scale": scale, "page_found": found}
            if found:
                capture_window(hwnd, out_dir / shot.filename)
                entry["clipped_buttons"] = clipped_buttons(hwnd)
            manifest["shots"].append(entry)
            print(json.dumps(entry, ensure_ascii=False), flush=True)
    finally:
        kill_owned_tree(process)
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    clipped = sum(bool(entry.get("clipped_buttons")) for entry in manifest["shots"])
    missing = sum(not entry["page_found"] for entry in manifest["shots"])
    print(f"完成：{len(manifest['shots'])} 张（页面未找到 {missing}，有按钮超出窗口 {clipped}）。输出：{out_dir}")
    return 0 if not missing else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--exe", type=Path, help="VideoRepublishForge.Frontend.exe (default: the development Debug build)")
    parser.add_argument("--configuration", choices=("Debug", "Release"), default="Debug")
    parser.add_argument("--launch", choices=("host", "direct"), default="host",
                        help="host: main.py --frontend winui --synthetic; direct: the EXE alone (in-process prototype, no host)")
    parser.add_argument("--sizes", default="800x620,1200x850", help="client sizes in logical units, comma separated")
    parser.add_argument("--themes", default="light,dark")
    parser.add_argument("--backgrounds", default="off", help="off only for now (see the module docstring)")
    parser.add_argument("--out", type=Path, help="output directory; must be inside local_data/temp/ui-reference/winui")
    parser.add_argument("--settle", type=float, default=0.9, help="seconds to wait after a page change before the shot")
    parser.add_argument("--startup-timeout", type=float, default=40.0)
    parser.add_argument("--dry-run", action="store_true", help="print the planned files and exit without starting anything")
    options = parser.parse_args(argv)
    try:
        return run(options)
    except FixtureError as error:
        print(str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
