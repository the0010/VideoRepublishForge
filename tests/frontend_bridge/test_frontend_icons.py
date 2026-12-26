"""Icons, brand and the application icon of the WinUI front end (plan docs/winui-ui-parity-plan-20261030.md section 4).

Source-structure and data checks only. The two tests that need Qt (the outline raster comparison and the ICO writer) run
``frontend/winui/branding/*.py`` in a subprocess with the offscreen platform, so no QApplication ever exists in the test process, and
write into ``tmp_path`` only. Nothing here starts the front end or touches user data.
"""

from __future__ import annotations

import importlib.util
import os
import re
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from subforge_app.local_data_paths import (
    APP_ICON_PATH, FRONTEND_WINUI_APP_ICON_PATH, FRONTEND_WINUI_BUILD_DIR, LOCAL_DATA_DIR, PROJECT_ROOT,
    frontend_winui_build_paths,
)

_WINUI = PROJECT_ROOT / "frontend" / "winui"
_FRONTEND = _WINUI / "VideoRepublishForge.Frontend"
_BRANDING = _WINUI / "branding"
_ICONS_XAML = _FRONTEND / "Themes" / "Icons.xaml"
_X = "{http://schemas.microsoft.com/winfx/2006/xaml}"
_NS = "{http://schemas.microsoft.com/winfx/2006/xaml/presentation}"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _BRANDING / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def _icon_resources() -> dict[str, str]:
    root = ET.fromstring(_text(_ICONS_XAML))
    return {element.attrib[_X + "Key"]: (element.text or "") for element in root if element.tag == _X + "String"}


def _enum_members() -> list[str]:
    source = _text(_FRONTEND / "Infrastructure" / "IconMap.cs")
    body = re.search(r"public enum LineIconKind\s*\{(.*?)\}", source, re.DOTALL).group(1)
    return [name.strip() for name in re.sub(r"\s+", " ", body).split(",") if name.strip()]


def _subprocess(script: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, "-B", str(script), *args], cwd=PROJECT_ROOT, env=env, capture_output=True,
                          text=True, timeout=120, check=False)


# ---- line icons ------------------------------------------------------------------------------------------------------------

def test_the_line_icon_kinds_are_the_sixteen_qt_icons_in_qt_order():
    outlines = _load("line_outlines")
    qt_names = [name for name, _ in outlines.read_icons()]
    assert len(qt_names) == 16
    assert [name.title() for name in qt_names] == _enum_members()


def test_every_line_icon_is_ported_one_to_one_from_gui_line_icons():
    outlines = _load("line_outlines")
    resources = _icon_resources()
    for name, markup in outlines.read_icons():
        data = resources[f"VrfLine{name.title()}Data"]
        assert data == outlines.stroke_data(markup), name
        for d in re.findall(r'<path d="([^"]+)"', markup):
            lead = re.match(r"m\s*(" + outlines._NUMBER + r")[\s,]*(" + outlines._NUMBER + r")", d)
            # a leading relative move is written as the same absolute move followed by explicit relative line-tos; the rest is verbatim
            assert (d[lead.end():] if lead else d) in data, f"{name}: path data changed"
        assert len(re.findall(r"<(?:path|rect|circle)\b", markup)) >= 1


def test_the_generated_part_of_icons_xaml_is_current():
    """Icons.xaml's block between the markers is what branding/line_outlines.py would write (its check option, run in-process)."""
    outlines = _load("line_outlines")
    current = _text(_ICONS_XAML)
    section = outlines.xaml_section(outlines.read_icons(), with_outlines=False)
    for line in section.splitlines()[1:-1]:
        assert line in current, line[:80]
    assert outlines.BEGIN_MARK in current and outlines.END_MARK in current


def test_every_outline_resource_exists_spans_the_grid_and_follows_the_pattern_the_icon_needs():
    resources = _icon_resources()
    for kind in _enum_members():
        outline = resources[f"VrfLine{kind}Outline"]
        assert outline.startswith("F1 M"), kind                    # non-zero fill: overlapping stroke pieces must not cut holes
        assert outline.endswith("M0 0H.01V.01H0ZM23.99 23.99H24V24H23.99Z"), kind   # bounds pinned to the 24 x 24 grid
        numbers = [float(value) for value in re.findall(r"-?\d+(?:\.\d+)?", outline.removeprefix("F1"))]
        assert min(numbers) >= -1 and max(numbers) <= 25, f"{kind} leaves the 24 grid"


def test_icons_xaml_is_well_formed_xml_without_double_hyphens_in_comments():
    text = _text(_ICONS_XAML)
    ET.fromstring(text)
    for comment in re.findall(r"<!--(.*?)-->", text, re.DOTALL):
        assert "--" not in comment


@pytest.mark.serial
def test_the_outlines_look_like_what_qt_draws():
    """Rasterises Qt's own rendering of gui/line_icons.py and the outline path data of every icon and compares them."""
    result = _subprocess(_BRANDING / "line_outlines.py", "--verify")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("pixels differing") == 16


def test_line_icon_and_icon_binding_are_the_only_place_icons_are_built():
    icon = _text(_FRONTEND / "Controls" / "LineIcon.cs")
    assert "static class LineIcon" in icon and "new PathIcon" in icon and 'VrfLine{kind}Outline' in icon
    assert "ScaleTransform" in icon, "a PathIcon does not scale its geometry"
    binding = _text(_FRONTEND / "Infrastructure" / "IconBinding.cs")
    assert "RegisterAttached" in binding and "IconMap.Glyph(" in binding and "Enum.Parse<LineIconKind>" in binding


# ---- no Symbol and no raw code point in the front end ---------------------------------------------------------------------

def _sources() -> list[Path]:
    return [path for path in [*_FRONTEND.rglob("*.cs"), *_FRONTEND.rglob("*.xaml")] if "obj" not in path.relative_to(_FRONTEND).parts]


def _strip_comments(path: Path) -> str:
    text = _text(path)
    if path.suffix == ".xaml":
        return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    return re.sub(r'"(?:\\.|[^"\\\n])*"|//[^\n]*|/\*.*?\*/', lambda m: m.group(0) if m.group(0).startswith('"') else "", text, flags=re.DOTALL)


def test_no_page_names_a_symbol_or_writes_an_icon_code_point():
    offenders: list[str] = []
    for path in _sources():
        text = _strip_comments(path)
        name = str(path.relative_to(_FRONTEND))
        if re.search(r"\bSymbol(Icon)?\b", text) and "Symbol" not in path.name:
            offenders.append(f"{name}: Symbol")
        if re.search(r"[-]", text):
            offenders.append(f"{name}: private-use character")
        if re.search(r"&#x[EeFf][0-9A-Fa-f]{3};", text) or re.search(r"\\u[EeFf][0-9A-Fa-f]{3}", text):
            offenders.append(f"{name}: escaped code point")
        if re.search(r'\bIcon="[A-Za-z]+"', text) or re.search(r'QueryIcon="[A-Za-z]+"', text):
            offenders.append(f"{name}: Icon=\"...\" attribute (a Symbol by name)")
        if path.suffix == ".cs" and path.name != "IconMap.cs" and re.search(r"0x[EeFf][0-9A-Fa-f]{3}\b", text):
            offenders.append(f"{name}: hex code point")
    assert not offenders, offenders


def _icon_map_names() -> set[str]:
    source = _text(_FRONTEND / "Infrastructure" / "IconMap.cs")
    return set(re.findall(r'\["(\w+)"\]\s*=\s*0x[0-9A-Fa-f]{4}', source))


def test_every_icon_name_used_anywhere_exists_in_the_icon_map():
    known = _icon_map_names()
    assert len(known) > 40
    lines = {kind for kind in _enum_members()}
    used: dict[str, set[str]] = {}
    for path in _sources():
        text = _strip_comments(path)
        for name in re.findall(r'IconBinding\.Name="(\w+)"', text):
            used.setdefault(path.name, set()).add(name)
        for name in re.findall(r'IconBinding\.Glyph\("(\w+)"', text) + re.findall(r'IconText\("(\w+)"', text) + re.findall(r'\bicon: "(\w+)"', text):
            used.setdefault(path.name, set()).add(name)
        for name in re.findall(r'IconBinding\.SetName\([^,]+,\s*"(\w+)"', text):
            used.setdefault(path.name, set()).add(name)
        for name in re.findall(r'IconBinding\.Line="(\w+)"', text):
            assert name in lines, f"{path.name}: unknown line icon {name}"
    assert used, "no icon is used by any page?"
    for file, names in used.items():
        assert names <= known, f"{file}: {sorted(names - known)} are not in IconMap"


def test_navigation_items_have_a_product_line_icon_each_and_it_is_the_mapped_one():
    window = ET.fromstring(_text(_FRONTEND / "MainWindow.xaml"))
    # four workflows and the settings entry at the bottom (terms and components live inside settings, as in Qt)
    expected = {"translation": "Edit", "speech": "Microphone", "online": "Film", "submission": "Send", "settings": "Settings"}
    found: dict[str, str] = {}
    for element in window.iter(_NS + "NavigationViewItem"):
        tag = element.attrib.get("Tag")
        if tag:
            line = [value for key, value in element.attrib.items() if key.endswith("IconBinding.Line")]
            assert len(line) == 1, f"navigation entry {tag} has no line icon"
            found[tag] = line[0]
    assert found == expected
    # the settings entry is NavigationView's own item: it is named, tagged and iconned in code
    code = _text(_FRONTEND / "MainWindow.xaml.cs")
    assert "LineIconKind.Settings" in code and 'settingsItem.Tag = "settings"' in code
    # and the map the tests use agrees with it
    source = _text(_FRONTEND / "Infrastructure" / "IconMap.cs")
    for tag, kind in {**expected, "settings": "Settings"}.items():
        assert re.search(rf'\["{tag}"\]\s*=\s*LineIconKind\.{kind}\b', source), tag


def test_the_command_icons_follow_the_dedup_table():
    """Appendix A 6.6: no two different commands of a page share an icon unless they mean the same thing."""
    for page in ("OnlinePage", "SpeechPage", "TranslationWorkspacePage"):
        root = ET.fromstring(_text(_FRONTEND / "Pages" / f"{page}.xaml"))
        icons: dict[str, list[str]] = {}
        for element in root.iter():
            if element.tag in (_NS + "AppBarButton", _NS + "AppBarToggleButton"):
                name = [value for key, value in element.attrib.items() if key.endswith("IconBinding.Name")]
                if name:
                    icons.setdefault(name[0], []).append(element.attrib.get(_X + "Name", "?"))
        # Delete is only for real deletions of files or caches; Refresh/Sync/Cancel/Clear are never repeated by accident
        for repeated in ("Refresh", "Sync", "Cancel", "Clear", "Forward", "Next", "Up"):
            assert len(icons.get(repeated, [])) <= 1, f"{page}: {repeated} is used by {icons[repeated]}"
        assert "Delete" not in icons.get("Remove", []), page
    online = ET.fromstring(_text(_FRONTEND / "Pages" / "OnlinePage.xaml"))
    remove = [e for e in online.iter(_NS + "MenuFlyoutItem") if e.attrib.get(_X + "Name") == "RemoveButton"]
    assert len(remove) == 1 and not [k for k in remove[0].attrib if k.endswith("IconBinding.Name")], \
        "removing a task record does not delete a file and carries no Delete icon"


def test_overflow_menu_items_of_the_speech_and_online_pages_carry_an_icon_only_when_they_delete_data():
    """Appendix A 6.6 / design guide: overflow items have no icon by default; the ones that delete files or caches keep the delete icon."""
    for page in ("SpeechPage", "OnlinePage"):
        root = ET.fromstring(_text(_FRONTEND / "Pages" / f"{page}.xaml"))
        icons = {}
        for item in root.iter(_NS + "MenuFlyoutItem"):
            names = [value for key, value in item.attrib.items() if key.endswith("IconBinding.Name")]
            if names:
                icons[item.attrib.get(_X + "Name", "?")] = names[0]
        assert set(icons.values()) <= {"Delete"}, f"{page}: {icons}"
        # and no icon names two different commands of the page (the generic rule above only reads app bar buttons)
        everywhere: dict[str, list[str]] = {}
        for element in root.iter():
            names = [value for key, value in element.attrib.items() if key.endswith("IconBinding.Name")]
            if names and element.tag != _NS + "MenuFlyoutItem":
                everywhere.setdefault(names[0], []).append(element.attrib.get(_X + "Name", "?"))
        for repeated in ("Refresh", "Sync", "Cancel", "Clear", "Stop", "Pause", "Play"):
            assert len(everywhere.get(repeated, [])) <= 1, f"{page}: {repeated} is used by {everywhere[repeated]}"


# ---- the application icon -----------------------------------------------------------------------------------------------

def test_the_icon_path_is_a_managed_build_path_and_never_a_source_file():
    assert FRONTEND_WINUI_APP_ICON_PATH.suffix == ".ico"
    assert FRONTEND_WINUI_APP_ICON_PATH.is_relative_to(FRONTEND_WINUI_BUILD_DIR)
    assert FRONTEND_WINUI_BUILD_DIR.is_relative_to(LOCAL_DATA_DIR)
    assert Path(frontend_winui_build_paths()["app_icon"]) == FRONTEND_WINUI_APP_ICON_PATH
    assert not FRONTEND_WINUI_APP_ICON_PATH.is_relative_to(PROJECT_ROOT / "frontend")
    assert APP_ICON_PATH.suffix == ".svg" and APP_ICON_PATH.is_file()
    assert not list((PROJECT_ROOT / "frontend").rglob("*.ico")), "an .ico is a build product, not a source file"


def test_the_project_takes_the_icon_only_from_the_build_property_and_only_when_it_exists():
    project = _text(_FRONTEND / "VideoRepublishForge.Frontend.csproj")
    assert re.search(r"<PropertyGroup Condition=\"'\$\(VrfAppIcon\)' != '' and Exists\('\$\(VrfAppIcon\)'\)\">\s*<ApplicationIcon>\$\(VrfAppIcon\)</ApplicationIcon>", project)
    assert re.search(r"<Content Include=\"\$\(VrfAppIcon\)\" Link=\"Assets\\VideoRepublishForge\.ico\" CopyToOutputDirectory=\"PreserveNewest\"", project)
    assert project.count("VrfAppIcon") >= 5
    assert not re.search(r"<ApplicationIcon>[^$<]", project), "ApplicationIcon must not be a literal source path"


def test_the_build_script_makes_the_icon_with_the_project_python_before_msbuild():
    script = _text(_WINUI / "build.ps1")
    assert script.isascii(), "build.ps1 must stay ASCII (Windows PowerShell 5.1 reads BOM-less files as ANSI)"
    make = script.index("branding\\make_icon.py")
    build = script.index("Invoke-Dotnet $args2")
    assert make < build
    assert "& $ProjectPython -B $IconScript --output $IconPath" in script
    assert '"-p:VrfAppIcon=$IconPath"' in script
    assert "$ManagedPaths.app_icon" in script
    assert "app_icon" in frontend_winui_build_paths()


def test_the_main_window_sets_the_icon_from_the_build_output_and_skips_quietly_without_it():
    code = _text(_FRONTEND / "MainWindow.xaml.cs")
    body = code[code.index("private void ApplyWindowIcon()"):]
    body = body[:body.index("\n    }\n") + 7]
    assert '"Assets", "VideoRepublishForge.ico"' in body and "AppWindow.SetIcon(path)" in body
    assert "File.Exists(path)" in body and "Debug.WriteLine" in body and "catch (Exception" in body
    assert "ApplyWindowIcon();" in code[:code.index("private void ApplyWindowIcon()")]


def test_release_whitelist_carries_the_generator_scripts_and_never_an_icon():
    from tests.test_release_layout import FRONTEND_REQUIRED_FORBIDDEN_EXTENSIONS, _backup_array

    assert ".ico" in FRONTEND_REQUIRED_FORBIDDEN_EXTENSIONS and ".ico" in set(_backup_array("frontendForbiddenExtensions"))
    assert (_BRANDING / "make_icon.py").is_file() and (_BRANDING / "line_outlines.py").is_file()
    assert "frontend" in _backup_array("optionalSourceDirectories")        # the whole frontend/ tree, scripts included, is whitelisted
    assert not [p for p in _BRANDING.iterdir() if p.suffix.lower() in {".ico", ".png"}]


def test_ico_container_writer_is_exact():
    maker = _load("make_icon")
    ico = maker.build_ico([(16, b"A" * 10), (256, b"B" * 7)])
    assert struct.unpack("<HHH", ico[:6]) == (0, 1, 2)
    first = struct.unpack("<BBBBHHII", ico[6:22])
    second = struct.unpack("<BBBBHHII", ico[22:38])
    assert first == (16, 16, 0, 0, 1, 32, 10, 38) and second == (0, 0, 0, 0, 1, 32, 7, 48)   # 256 is written as 0
    assert ico[38:48] == b"A" * 10 and ico[48:] == b"B" * 7
    with pytest.raises(ValueError):
        maker.build_ico([])
    with pytest.raises(ValueError):
        maker.build_ico([(300, b"x")])
    assert maker.ICON_SIZES == (16, 20, 24, 32, 40, 48, 64, 256)


@pytest.mark.serial
def test_make_icon_renders_every_size_from_the_product_svg_into_the_given_file_only(tmp_path):
    target = tmp_path / "out" / "VideoRepublishForge.ico"
    result = _subprocess(_BRANDING / "make_icon.py", "--output", str(target))
    assert result.returncode == 0, result.stdout + result.stderr
    data = target.read_bytes()
    count = struct.unpack("<HHH", data[:6])[2]
    assert count == 8
    sizes = []
    for index in range(count):
        width, height, _, _, planes, bits, length, offset = struct.unpack("<BBBBHHII", data[6 + 16 * index:22 + 16 * index])
        assert (width, height, planes, bits) == (width, width, 1, 32)
        assert data[offset:offset + 8] == b"\x89PNG\r\n\x1a\n" and offset + length <= len(data)
        sizes.append(width or 256)
    assert sizes == [16, 20, 24, 32, 40, 48, 64, 256]
    assert not list(tmp_path.glob("**/*.tmp"))


def test_make_icon_reports_a_missing_source_without_writing(tmp_path):
    result = _subprocess(_BRANDING / "make_icon.py", "--source", str(tmp_path / "missing.svg"), "--output", str(tmp_path / "x.ico"))
    assert result.returncode == 2 and not (tmp_path / "x.ico").exists()


# ---- the brand in the navigation pane -----------------------------------------------------------------------------------

def test_the_pane_brand_is_the_svg_path_filled_with_the_accent_colour():
    svg = ET.fromstring(_text(APP_ICON_PATH))
    paths = [element for element in svg.iter() if element.tag.endswith("path")]
    assert len(paths) == 1
    window = ET.fromstring(_text(_FRONTEND / "MainWindow.xaml"))
    marks = [element for element in window.iter(_NS + "PathIcon") if element.attrib.get(_X + "Name") == "BrandMark"]
    assert len(marks) == 1
    assert marks[0].attrib["Data"] == paths[0].attrib["d"], "the navigation brand and resources/branding/videorepublishforge.svg differ"
    assert marks[0].attrib["Foreground"] == "{ThemeResource VrfAccentBrush}"
    assert paths[0].attrib.get("fill-rule") == "evenodd"      # the XAML path mini-language also defaults to even-odd
    # the mark alone, 32 px, in a head of at least 88 (Qt): no product name beside it and nothing hides the mark
    header = next(element for element in window.iter() if element.attrib.get(_X + "Name") == "BrandHeader")
    assert not any(element.attrib.get(_X + "Name") == "BrandText" for element in window.iter())
    viewbox = next(element for element in header.iter(_NS + "Viewbox"))
    assert viewbox.attrib["Width"] == viewbox.attrib["Height"] == "32"
    top, bottom = (float(value) for value in header.attrib["Margin"].split(",")[1::2])
    assert float(header.attrib["MinHeight"]) + top + bottom >= 88
    assert "BrandMark" not in _text(_FRONTEND / "MainWindow.xaml.cs")
