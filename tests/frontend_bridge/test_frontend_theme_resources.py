"""Source-structure guards for the WinUI theme resources (W2: Palette / Metrics / ControlMap / Typography / Icons / Styles).

Nothing here starts the front end. The files are parsed as XML / text; the Qt tokens they mirror are read as literals from the Qt
source files with ``ast`` (importing ``gui.*`` would pull in Qt). The one optional check reads the WinUI theme file in the NuGet cache
under ``local_data`` and is skipped when that cache is absent.
"""

from __future__ import annotations

import ast
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend/winui/VideoRepublishForge.Frontend"
THEMES = FRONTEND / "Themes"
X = "{http://schemas.microsoft.com/winfx/2006/xaml}"
NS = "{http://schemas.microsoft.com/winfx/2006/xaml/presentation}"

MERGE_ORDER = ["Palette", "Metrics", "ControlMap", "Typography", "Icons", "Styles"]


def _theme_text(name: str) -> str:
    return (THEMES / f"{name}.xaml").read_text(encoding="utf-8-sig")


def _theme_root(name: str) -> ET.Element:
    return ET.fromstring(_theme_text(name))


def _theme_dictionaries(name: str) -> dict[str, ET.Element]:
    root = _theme_root(name)
    holder = root.find(f"{NS}ResourceDictionary.ThemeDictionaries")
    assert holder is not None, f"{name}.xaml has no ThemeDictionaries"
    return {child.attrib[f"{X}Key"]: child for child in holder}


def _brushes(dictionary: ET.Element) -> dict[str, str]:
    return {child.attrib[f"{X}Key"]: child.attrib["Color"] for child in dictionary if child.tag == f"{NS}SolidColorBrush"}


def _aliases(dictionary: ET.Element) -> dict[str, str]:
    return {child.attrib[f"{X}Key"]: child.attrib["ResourceKey"] for child in dictionary if child.tag == f"{NS}StaticResource"}


def _top_level_resources(name: str) -> dict[str, str]:
    """Non-themed ``x:Key`` entries (doubles, thicknesses, radii, font families) with their text."""
    out: dict[str, str] = {}
    for child in _theme_root(name):
        key = child.attrib.get(f"{X}Key")
        if key and not child.tag.endswith("ThemeDictionaries"):
            out[key] = (child.text or "").strip()
    return out


def _literals(path: Path) -> dict[str, object]:
    """Module-level literal assignments of a Python file (tuples, numbers, strings, dicts of literals)."""
    values: dict[str, object] = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                values[node.targets[0].id] = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                pass
    return values


def _swiss_colors(name: str) -> dict[str, str]:
    for node in ast.parse((ROOT / "gui/design_tokens.py").read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name:
            return {kw.arg: kw.value.value for kw in node.value.keywords if isinstance(kw.value, ast.Constant)}
    raise AssertionError(name)


def _csharp_arrays(path: Path) -> dict[str, list[str]]:
    text = path.read_text(encoding="utf-8-sig")
    return {name: re.findall(r'"(\w+)"', body) for name, body in re.findall(r"public static readonly string\[\] (\w+) =\s*\{(.*?)\};", text, re.S)}


# ---- merge order and the removed Tokens.xaml ---------------------------------------------------------------------------


def test_tokens_xaml_is_gone_and_nothing_refers_to_it():
    assert not (THEMES / "Tokens.xaml").exists()
    assert sorted(path.stem for path in THEMES.glob("*.xaml")) == sorted(MERGE_ORDER)
    for path in [*FRONTEND.rglob("*.cs"), *FRONTEND.rglob("*.xaml"), *FRONTEND.rglob("*.csproj")]:
        if "obj" in path.relative_to(FRONTEND).parts:
            continue
        assert "Tokens.xaml" not in path.read_text(encoding="utf-8-sig"), path
    # The old lookup of a merged dictionary by a substring of its Source breaks when the file is split: the registry replaced it.
    appearance = (FRONTEND / "Infrastructure/Appearance.cs").read_text(encoding="utf-8-sig")
    assert "Source" not in appearance.replace("UriSource", "") and "TokenRegistry" in appearance


def test_app_merges_the_dictionaries_in_the_documented_order():
    app = ET.fromstring((FRONTEND / "App.xaml").read_text(encoding="utf-8-sig"))
    merged = next(app.iter(f"{NS}ResourceDictionary.MergedDictionaries"))
    entries = [child.attrib.get("Source", child.tag.split("}")[1]) for child in merged]
    assert entries == ["XamlControlsResources", *[f"Themes/{name}.xaml" for name in MERGE_ORDER]]
    # ControlMap must come after the library: it overrides native keys.
    assert entries.index("Themes/ControlMap.xaml") > entries.index("XamlControlsResources")


# ---- palette ---------------------------------------------------------------------------------------------------------


def test_palette_has_light_dark_and_high_contrast_with_the_same_keys_and_markers():
    themes = _theme_dictionaries("Palette")
    assert set(themes) == {"Light", "Dark", "HighContrast"}
    light, dark, contrast = (_brushes(themes[name]) for name in ("Light", "Dark", "HighContrast"))
    assert set(light) == set(dark) == set(contrast)
    assert all(re.fullmatch(r"Vrf\w+Brush", key) for key in light)
    for name in ("Light", "Dark"):
        marker = [child for child in themes[name] if child.attrib.get(f"{X}Key") == "VrfPaletteMarker"]
        assert marker, f"{name} dictionary lacks the registry marker"
    assert all(value.startswith("{ThemeResource SystemColor") for value in contrast.values())
    assert all(re.fullmatch(r"#[0-9A-F]{6}([0-9A-F]{2})?", value) for value in [*light.values(), *dark.values()])


def test_palette_core_colours_match_the_qt_tokens():
    themes = _theme_dictionaries("Palette")
    mapping = {"background": "VrfAppBackground", "surface": "VrfSurface", "sidebar": "VrfSidebar", "text": "VrfText", "muted": "VrfMuted",
               "line": "VrfLine", "hover": "VrfHover", "selected": "VrfSelected", "danger": "VrfDanger", "danger_soft": "VrfDangerSoft"}
    for name, qt in (("Light", "_LIGHT"), ("Dark", "_DARK")):
        colors, tokens = _brushes(themes[name]), _swiss_colors(qt)
        for token, key in mapping.items():
            assert colors[f"{key}Brush"] == tokens[token].upper(), f"{name} {key}: {colors[f'{key}Brush']} != Qt {token} {tokens[token]}"
        assert colors["VrfAccentBrush"] == "#F16B52"                                  # DEFAULT_ACCENT_COLOR
        assert colors["VrfOnAccentBrush"] == "#17191B"                                # the Qt rule for the default accent
        # Control fills are the Qt surface / hover / selected roles; disabled = hover.
        assert colors["VrfControlFillBrush"] == colors["VrfPopupFillBrush"] == colors["VrfDialogFillBrush"] == tokens["surface"].upper()
        assert colors["VrfControlFillHoverBrush"] == colors["VrfControlFillDisabledBrush"] == colors["VrfHoverFillBrush"] == tokens["hover"].upper()
        assert colors["VrfControlFillPressedBrush"] == colors["VrfSelectedFillBrush"] == tokens["selected"].upper()
        assert colors["VrfPaneRowSelectedBrush"] == tokens["selected"].upper() and colors["VrfPaneRowHoverBrush"] == tokens["hover"].upper()
    assert _brushes(themes["Light"])["VrfAccentSoftBrush"] == "#FEF1EB" and _brushes(themes["Dark"])["VrfAccentSoftBrush"] == "#3D2E2D"


def test_palette_state_badge_colours_match_task_state_badge():
    states = _literals(ROOT / "gui/components/task_state_badge.py")["STATE_COLORS"]
    themes = _theme_dictionaries("Palette")
    for state, (light, dark) in states.items():
        for name, (fg, bg) in (("Light", light), ("Dark", dark)):
            colors = _brushes(themes[name])
            assert colors[f"VrfState{state.capitalize()}FgBrush"] == fg.upper()
            assert colors[f"VrfState{state.capitalize()}BgBrush"] == bg.upper()
    light, dark = _brushes(themes["Light"]), _brushes(themes["Dark"])
    assert (light["VrfWarningBrush"], light["VrfSuccessBrush"], light["VrfDangerForegroundBrush"]) == ("#795307", "#176242", "#9F2B20")
    assert (dark["VrfWarningBrush"], dark["VrfSuccessBrush"], dark["VrfDangerForegroundBrush"]) == ("#F0CC83", "#87D7B0", "#FFB4A6")


def test_opacity_groups_only_list_palette_brushes_and_keep_text_opaque():
    groups = _csharp_arrays(FRONTEND / "Infrastructure/TokenGroups.cs")
    assert set(groups) >= {"Surface", "Control", "AccentFill", "Popup", "AlwaysOpaque"}
    palette = set(_brushes(_theme_dictionaries("Palette")["Light"]))
    listed = [key for name in ("Surface", "Control", "AccentFill", "Popup", "AlwaysOpaque") for key in groups[name]]
    assert len(listed) == len(set(listed)), "a brush is in two groups"
    assert set(listed) == palette, f"groups and palette differ: {set(listed) ^ palette}"
    for key in ("VrfTextBrush", "VrfMutedBrush", "VrfLineBrush", "VrfAccentBrush", "VrfOnAccentBrush", "VrfDialogFillBrush"):
        assert key in groups["AlwaysOpaque"], key
    # The text of every status badge stays opaque while its background follows the control opacity.
    assert {key for key in groups["AlwaysOpaque"] if key.endswith("FgBrush")} == {f"VrfState{s}FgBrush" for s in ("Neutral", "Running", "Paused", "Completed", "Failed")}
    assert {key for key in groups["Control"] if key.endswith("BgBrush")} == {f"VrfState{s}BgBrush" for s in ("Neutral", "Running", "Paused", "Completed", "Failed")}


# ---- control map -----------------------------------------------------------------------------------------------------


def test_control_map_aliases_native_keys_onto_existing_palette_brushes():
    themes = _theme_dictionaries("ControlMap")
    assert set(themes) == {"Light", "Dark"}, "HighContrast is deliberately absent so the system colours win"
    light, dark = _aliases(themes["Light"]), _aliases(themes["Dark"])
    assert light == dark and len(light) >= 60
    palette = _theme_dictionaries("Palette")
    for name in ("Light", "Dark"):
        brushes = _brushes(palette[name])
        missing = {key: target for key, target in light.items() if target not in brushes}
        assert not missing, f"{name}: aliases point at unknown palette brushes {missing}"
    for name in ("Light", "Dark"):
        literal = _brushes(themes[name])
        assert literal == {"NavigationViewContentBackground": "Transparent"}
        assert any(child.attrib.get(f"{X}Key") == "VrfControlMapMarker" for child in themes[name])
    # No native key is both an alias and a literal, and none is defined twice.
    for name in ("Light", "Dark"):
        keys = [child.attrib[f"{X}Key"] for child in themes[name]]
        assert len(keys) == len(set(keys)), f"{name}: a key is defined twice"


def test_control_map_text_icons_and_borders_never_alias_translucent_fills():
    groups = _csharp_arrays(FRONTEND / "Infrastructure/TokenGroups.cs")
    translucent = set(groups["Surface"] + groups["Control"] + groups["AccentFill"] + groups["Popup"])
    aliases = _aliases(_theme_dictionaries("ControlMap")["Light"])
    for key, target in aliases.items():
        if re.search(r"(Foreground|BorderBrush|Border\w*Brush|Stroke\w*|Glyph\w*|SelectionIndicator\w*|PillFill|TextFillColor\w*|ThemeBrush)", key):
            assert target not in translucent, f"{key} would become translucent through {target}"
    # Dialogs and tool tips keep an opaque surface (ui-design-guide: independent dialogs do not inherit the transparency).
    for key in ("ContentDialogBackground", "ToolTipBackground"):
        assert aliases[key] == "VrfDialogFillBrush"
    for key in ("FlyoutPresenterBackground", "MenuFlyoutPresenterBackground", "ComboBoxDropDownBackground"):
        assert aliases[key] == "VrfPopupFillBrush"
    for key in ("ButtonBackground", "TextControlBackground", "ComboBoxBackground"):
        assert aliases[key] == "VrfControlFillBrush"
    assert aliases["AccentButtonBackground"] == "VrfAccentFillBrush"
    assert aliases["NavigationViewDefaultPaneBackground"] == aliases["NavigationViewExpandedPaneBackground"] == "VrfSidebarBrush"


def test_control_map_covers_every_dropdown_and_popup_family():
    """A drop-down that is not mapped keeps the library's own colours (AutoSuggestBox even a real AcrylicBrush), ignoring the palette,
    the accent and the popup / control opacity. Every control family that opens a popup must have its surface, border, item and chevron keys."""
    aliases = _aliases(_theme_dictionaries("ControlMap")["Light"])
    # Popup surfaces: one fill (the popup opacity group) and the line colour as border, for every kind of popup.
    for key in ("ComboBoxDropDownBackground", "FlyoutPresenterBackground", "MenuFlyoutPresenterBackground", "CommandBarOverflowPresenterBackground",
                "CommandBarFlyoutBackground", "AutoSuggestBoxSuggestionsListBackground", "NumberBoxPopupBackground",
                "DatePickerFlyoutPresenterBackground", "TimePickerFlyoutPresenterBackground"):
        assert aliases.get(key) == "VrfPopupFillBrush", key
    for key in ("ComboBoxDropDownBorderBrush", "FlyoutBorderThemeBrush", "MenuFlyoutPresenterBorderBrush", "CommandBarOverflowPresenterBorderBrush",
                "CommandBarFlyoutBorderBrush", "AutoSuggestBoxSuggestionsListBorderBrush", "NumberBoxPopupBorderBrush",
                "DatePickerFlyoutPresenterBorderBrush", "TimePickerFlyoutPresenterBorderBrush"):
        assert aliases.get(key) == "VrfLineBrush", key
    # No other popup-surface key may point anywhere but the popup fill (the dialog and tool tip fills are the documented opaque exceptions).
    for key, target in aliases.items():
        if re.fullmatch(r"\w*(Flyout\w*Presenter|DropDown|SuggestionsList|Popup|OverflowPresenter|CommandBarFlyout)Background", key):
            assert target == "VrfPopupFillBrush", f"{key} -> {target}"
    # Every state family of the items inside those popups: rest / hover / pressed / disabled text and hover / pressed fills.
    families = {
        "ComboBoxItem": ("ForegroundPointerOver", "ForegroundPressed", "ForegroundDisabled", "ForegroundSelectedUnfocused",
                         "BackgroundSelectedUnfocused", "BackgroundSelectedPressed"),
        "MenuFlyoutItem": ("ForegroundPressed", "ForegroundDisabled", "KeyboardAcceleratorTextForeground"),
        "MenuFlyoutSubItem": ("BackgroundPointerOver", "BackgroundPressed", "BackgroundSubMenuOpened", "Foreground", "ForegroundDisabled",
                              "Chevron", "ChevronPressed", "ChevronDisabled"),
        "ToggleMenuFlyoutItem": ("BackgroundPointerOver", "BackgroundPressed", "Foreground", "ForegroundDisabled", "CheckGlyphForeground"),
        "CommandBarFlyoutAppBarButton": ("BackgroundPointerOver", "BackgroundPressed", "Foreground", "ForegroundDisabled"),
        "SplitButton": ("Background", "BackgroundPointerOver", "BackgroundPressed", "BackgroundDisabled", "Foreground", "ForegroundDisabled",
                        "BorderBrush", "BorderBrushDivider", "ForegroundSecondary", "BackgroundChecked"),
        "DropDownButton": ("ForegroundSecondary", "ForegroundSecondaryPointerOver", "ForegroundSecondaryPressed"),
        "ComboBoxDropDownGlyph": ("Foreground", "ForegroundDisabled", "ForegroundFocused"),
    }
    for prefix, suffixes in families.items():
        missing = [prefix + suffix for suffix in suffixes if prefix + suffix not in aliases]
        assert not missing, f"unmapped drop-down keys: {missing}"
    # Hover and pressed rows use the shared hover / selected fills, exactly like the other lists.
    for key in ("MenuFlyoutSubItemBackgroundPointerOver", "ToggleMenuFlyoutItemBackgroundPointerOver", "CommandBarFlyoutAppBarButtonBackgroundPointerOver"):
        assert aliases[key] == "VrfHoverFillBrush", key
    for key in ("MenuFlyoutSubItemBackgroundPressed", "ToggleMenuFlyoutItemBackgroundPressed", "ComboBoxItemBackgroundSelectedPressed"):
        assert aliases[key] == "VrfSelectedFillBrush", key
    # A split button looks like the other buttons: same control fill group, accent when checked.
    assert aliases["SplitButtonBackground"] == aliases["ButtonBackground"] == "VrfControlFillBrush"
    assert aliases["SplitButtonBackgroundChecked"] == aliases["AccentButtonBackground"] == "VrfAccentFillBrush"
    assert aliases["SplitButtonBorderBrushPointerOver"] == aliases["ButtonBorderBrushPointerOver"]
    # Light and Dark carry the identical set, so a theme switch cannot drop a drop-down back to library colours.
    assert aliases == _aliases(_theme_dictionaries("ControlMap")["Dark"])


def test_every_dropdown_control_in_use_belongs_to_a_mapped_family():
    """The pages create ComboBox / DropDownButton / SplitButton / MenuFlyout / AutoSuggestBox in XAML and in C#. The mapping is a theme resource,
    so both reach it, but a NEW popup control type must be added to ControlMap before it is used: this lists the types the sources use today."""
    used: set[str] = set()
    pattern = re.compile(r"(?:<|\bnew\s+)(ComboBox|DropDownButton|SplitButton|ToggleSplitButton|MenuFlyoutSubItem|MenuFlyout|AutoSuggestBox|"
                         r"DatePicker|TimePicker|CalendarDatePicker|CommandBarFlyout|CommandBar|ColorPicker|TeachingTip|ToggleMenuFlyoutItem|RadioMenuFlyoutItem)\b")
    for path in [*FRONTEND.rglob("*.xaml"), *FRONTEND.rglob("*.cs")]:
        if "obj" in path.relative_to(FRONTEND).parts or path.parent.name == "Themes":
            continue
        used.update(pattern.findall(path.read_text(encoding="utf-8-sig")))
    # RadioMenuFlyoutItem reads the MenuFlyoutItem / MenuFlyoutSubItem / ToggleMenuFlyoutItem keys; ColorPicker is content of a Flyout, not a drop-down surface.
    mapped = {"ComboBox", "DropDownButton", "SplitButton", "MenuFlyout", "MenuFlyoutSubItem", "RadioMenuFlyoutItem", "AutoSuggestBox", "ColorPicker", "CommandBar"}
    assert used <= mapped, f"popup control types without a ControlMap family: {sorted(used - mapped)}"


def _winui_theme_text() -> str | None:
    package = ROOT / "local_data/cache/nuget/packages/microsoft.windowsappsdk.winui"
    files = sorted(package.glob("*/lib/net6.0-windows10.0.17763.0/Microsoft.WinUI/Themes/generic.xaml")) if package.is_dir() else []
    return files[-1].read_text(encoding="utf-8-sig") if files else None


def _winui_theme_keys() -> set[str] | None:
    text = _winui_theme_text()
    return None if text is None else set(re.findall(r'x:Key="([^"]+)"', text))


# ---- system blur behind the drop-down, suggestion, spin and flyout popups (Infrastructure/PopupBackdrop.cs) ---------------

POPUP_BACKDROP = FRONTEND / "Infrastructure/PopupBackdrop.cs"


def _code_without_comments(path: Path) -> str:
    return "\n".join(line for line in path.read_text(encoding="utf-8-sig").splitlines() if not line.strip().startswith("//"))


def test_popup_backdrop_is_attached_once_from_the_main_window():
    window = (FRONTEND / "MainWindow.xaml.cs").read_text(encoding="utf-8-sig")
    assert len(re.findall(r"PopupBackdrop\.Attach\(this, RootGrid\)", window)) == 1
    code = _code_without_comments(POPUP_BACKDROP)
    # One scan per layout pass over the open popups of the window: XAML, C# and ContentDialog popups need no per-control hook.
    assert "root.LayoutUpdated" in code and "VisualTreeHelper.GetOpenPopupsForXamlRoot" in code
    # The scan never runs against a closed window (SystemBackdrop access after Closed is an access violation).
    assert re.search(r"if \(window\.IsClosed \|\| root\.XamlRoot", code)


def test_popup_backdrop_pins_open_popups_to_the_root_theme():
    code = _code_without_comments(POPUP_BACKDROP)
    # A popup tree can keep the theme it was first themed with (dark drop-down after a dark to light switch).
    assert "Handle(popup, root.RequestedTheme)" in code
    assert "child.RequestedTheme != theme) child.RequestedTheme = theme" in code


def test_popup_backdrop_is_an_element_under_the_popup_fill_not_a_popup_level_backdrop():
    code = _code_without_comments(POPUP_BACKDROP)
    # Popup.SystemBackdrop / FlyoutBase.SystemBackdrop only work before the popup opens (a combo-box popup also wraps its border in a sizeless Canvas).
    assert not re.search(r"\.SystemBackdrop\s*=(?!=)", code), "the backdrop must be a SystemBackdropElement inside the surface, not a popup-level one"
    assert "new SystemBackdropElement" in code and "new DesktopAcrylicBackdrop()" in code
    # Order inside the surface: backdrop, then the fill that was the surface's Background, then the content.
    assert code.index("stack.Children.Add(layers.Backdrop)") < code.index("stack.Children.Add(layers.Fill)") < code.index("stack.Children.Add(content)")
    assert code.index("grid.Children.Insert(0, layers.Fill)") < code.index("grid.Children.Insert(0, layers.Backdrop)")  # inserted at 0 => backdrop ends up first
    assert "host.Background = null" in code and "grid.Background = null" in code
    # Corners: the inner radius (outer minus the border thickness) on both layers, and the padding reached with a negative margin.
    for corner in ("TopLeft", "TopRight", "BottomRight", "BottomLeft"):
        assert f"Math.Max(0, outer.{corner} - line)" in code
    assert "CornerRadius = inner" in code and code.count("CornerRadius = inner") == 2
    assert "new Thickness(-padding.Left, -padding.Top, -padding.Right, -padding.Bottom)" in code and code.count("Margin = reach") == 2
    # The layers are decoration: no hit testing, hidden from the accessibility tree.
    assert code.count("IsHitTestVisible = false") == 2 and "AccessibilityView.Raw" in code


def test_popup_backdrop_leaves_the_popup_opacity_and_the_other_popups_alone():
    code = _code_without_comments(POPUP_BACKDROP)
    # The popup opacity setting still decides everything: the fill is the VrfPopupFillBrush instance (looked up again per theme), this code
    # only READS its colour / Opacity (to switch the backdrop off while it is opaque) and never writes a brush value.
    groups = _csharp_arrays(FRONTEND / "Infrastructure/TokenGroups.cs")
    constant = re.search(r'public const string FillKey = "(\w+)";', code)
    assert constant and groups["Popup"] == [constant.group(1)] == ["VrfPopupFillBrush"]
    assert not re.search(r"\.(Opacity|Color)\s*=(?!=)", code), "PopupBackdrop must not write brush values; Appearance owns them"
    assert "solid.Opacity >= 0.999" in code and "solid.Color.A == 255" in code
    assert "TokenRegistry.Get(FillKey" in code and "ActualThemeChanged" in code
    appearance = (FRONTEND / "Infrastructure/Appearance.cs").read_text(encoding="utf-8-sig")
    assert "TokenRegistry.SetOpacity(TokenGroups.Popup, opacities.Popup)" in appearance
    # The surfaces really are aliased to that brush, so the fill that moves into the layer is the popup fill.
    aliases = _aliases(_theme_dictionaries("ControlMap")["Light"])
    for key in ("ComboBoxDropDownBackground", "AutoSuggestBoxSuggestionsListBackground", "NumberBoxPopupBackground", "FlyoutPresenterBackground"):
        assert aliases[key] == "VrfPopupFillBrush", key
    # Allow-list only: flyout presenters and the popup parts of ComboBox / AutoSuggestBox / NumberBox. Menus and command-bar flyouts already have
    # the library's own backdrop; tool tips and the content dialog stay opaque.
    assert "popup.Child is FlyoutPresenter" in code and "node is ComboBox or AutoSuggestBox or NumberBox" in code
    for other in ("ContentDialog", "ToolTip", "MenuFlyout", "CommandBarFlyout", "TeachingTip"):
        assert other not in code, f"PopupBackdrop must not touch {other}"
    # No blur while high contrast is on or the system has transparency effects off; the backdrop is collapsed then.
    assert "SystemAppearance.HighContrast" in code and "SystemAppearance.TransparencyEnabled" in code
    assert "SystemAppearance.Changed += RefreshAvailability" in code and "Visibility.Collapsed" in code


def test_popup_backdrop_surface_names_exist_in_the_winui_theme_resources():
    names = re.search(r"SurfaceNames = \{([^}]*)\}", POPUP_BACKDROP.read_text(encoding="utf-8-sig"))
    assert names
    surface_names = re.findall(r'"(\w+)"', names.group(1))
    assert surface_names == ["PopupBorder", "SuggestionsContainer", "PopupContentRoot"]
    text = _winui_theme_text()
    if text is None:
        pytest.skip("the WinAppSDK package is not in local_data/cache/nuget")
    for name in surface_names:
        assert f'x:Name="{name}"' in text, f"the library template has no part named {name}"
    # The reason for the injection: the library gives only menus a backdrop, not the presenter of a plain flyout.
    flyout = re.search(r'<Style x:Key="DefaultFlyoutPresenterStyle".*?</Style>', text, re.S)
    menu = re.search(r'<Style TargetType="MenuFlyoutPresenter" x:Key="DefaultMenuFlyoutPresenterStyle">.*?</Style>', text, re.S)
    assert flyout and menu
    assert 'Property="SystemBackdrop"' not in flyout.group(0)
    assert 'Property="SystemBackdrop"' in menu.group(0)


def test_every_control_map_key_exists_in_the_winui_theme_resources():
    keys = _winui_theme_keys()
    if keys is None:
        pytest.skip("the WinAppSDK package is not in local_data/cache/nuget")
    mapped = set(_aliases(_theme_dictionaries("ControlMap")["Light"])) | {"NavigationViewContentBackground"}
    assert not mapped - keys, f"keys that WinAppSDK does not define: {sorted(mapped - keys)}"
    # Metrics and Typography replace these system keys.
    assert {"ControlCornerRadius", "OverlayCornerRadius", "ContentControlThemeFontFamily", "PivotHeaderItemFontSize"} <= keys


# ---- metrics, typography, styles -------------------------------------------------------------------------------------


def test_metrics_match_the_qt_design_tokens():
    qt = _literals(ROOT / "gui/design_tokens.py")
    metrics = _top_level_resources("Metrics")

    def thickness(value: tuple[int, ...]) -> str:
        return ",".join(str(part) for part in value)

    assert metrics["VrfPageMargin"] == thickness(qt["PAGE_CONTENT_MARGINS"])
    assert metrics["VrfPanelPadding"] == thickness(qt["PANEL_CONTENT_MARGINS"])
    for key, constant in {
        "VrfSectionSpacing": "PAGE_SECTION_SPACING", "VrfToolbarSpacing": "TOOLBAR_SPACING", "VrfSettingsMaxWidth": "SETTINGS_CONTENT_MAX_WIDTH",
        "VrfPaneWidth": "PANE_DEFAULT_WIDTH", "VrfPaneMinWidth": "PANE_MIN_WIDTH", "VrfPaneMaxWidth": "PANE_MAX_WIDTH",
        "VrfPaneRowHeight": "PANE_ROW_HEIGHT", "VrfStatusProgressHeight": "STATUS_BAR_PROGRESS_HEIGHT", "VrfLogDrawerMaxHeight": "LOG_DRAWER_MAX_HEIGHT",
        "VrfCompactContentWidth": "COMPACT_CONTENT_WIDTH", "VrfSettingsNavWidth": "SETTINGS_NAV_WIDTH", "VrfNavHeaderHeight": "SETTINGS_NAV_HEADER_HEIGHT",
        "VrfNavRowHeight": "SETTINGS_NAV_ROW_HEIGHT", "VrfNavHeaderFontSize": "SETTINGS_NAV_HEADER_FONT_SIZE",
        "VrfNavRowFontSize": "SETTINGS_NAV_ROW_FONT_SIZE", "VrfNavRowIndent": "SETTINGS_NAV_ROW_INDENT",
        "VrfSurfaceRadius": "PANEL_RADIUS", "VrfRowRadius": "PANE_ROW_RADIUS",
    }.items():
        assert float(metrics[key]) == float(qt[constant]), f"{key} != {constant}"
    # One radius for button, input and combo box (Qt had 8 and 3), and a larger one for cards.
    assert metrics["ControlCornerRadius"] == metrics["VrfControlRadius"] == metrics["OverlayCornerRadius"] == "8"
    assert (metrics["VrfBadgeRadius"], metrics["VrfCardRadius"]) == ("5", "10")


def test_typography_uses_one_body_size_and_the_qt_title_sizes():
    qt = _literals(ROOT / "gui/design_tokens.py")
    typography = _top_level_resources("Typography")
    assert float(typography["VrfPageTitleFontSize"]) == qt["PAGE_TITLE_PIXEL_SIZE"] == 22
    assert float(typography["VrfDocTitleFontSize"]) == qt["DOCUMENT_TITLE_PIXEL_SIZE"] == 15
    assert float(typography["VrfBodyFontSize"]) == 14 and float(typography["VrfCaptionFontSize"]) == 12
    assert float(typography["PivotHeaderItemFontSize"]) == 14                  # the Pivot header would otherwise be 24, above the page title
    assert "Microsoft YaHei UI" in typography["VrfFontFamily"]
    assert typography["ContentControlThemeFontFamily"] == typography["VrfFontFamily"]


def _resource_references() -> set[str]:
    refs: set[str] = set()
    for path in [*FRONTEND.rglob("*.xaml")]:
        if "obj" not in path.relative_to(FRONTEND).parts:
            refs.update(re.findall(r"\{(?:Static|Theme)Resource (Vrf\w+)\}", path.read_text(encoding="utf-8-sig")))
    for path in [*FRONTEND.rglob("*.cs")]:
        if "obj" not in path.relative_to(FRONTEND).parts:
            refs.update(re.findall(r'"(Vrf\w+(?:Style|Radius|Margin|Spacing|Width|Brush))"', path.read_text(encoding="utf-8-sig")))
    return refs


def test_every_vrf_resource_that_a_page_or_style_uses_is_defined():
    defined = set(_brushes(_theme_dictionaries("Palette")["Light"]))
    for name in ("Metrics", "Typography", "Styles", "Icons"):
        defined |= set(_top_level_resources(name))
    defined |= {key for key in re.findall(r'x:Key="(Vrf\w+)"', _theme_text("Styles"))}
    # Pages that define their own local styles (Controls/*.xaml) are allowed to use them.
    for path in FRONTEND.rglob("*.xaml"):
        if "obj" not in path.relative_to(FRONTEND).parts and path.parent.name != "Themes":
            defined |= set(re.findall(r'x:Key="(Vrf\w+)"', path.read_text(encoding="utf-8-sig")))
    undefined = _resource_references() - defined
    assert not undefined, f"used but not defined: {sorted(undefined)}"


def test_named_styles_exist_and_refer_to_other_dictionaries_lazily():
    text = _theme_text("Styles")
    for key in ("VrfCardStyle", "VrfSurfaceStyle", "VrfPaneStyle", "VrfPageHeaderStyle", "VrfAccentButtonStyle", "VrfSecondaryButtonStyle",
                "VrfDangerButtonStyle", "VrfSubtleButtonStyle", "VrfPaneRowStyle", "VrfDangerTextStyle", "VrfWarningTextStyle", "VrfSuccessTextStyle"):
        assert f'x:Key="{key}"' in text, key
    # Palette and metrics are other files: brushes, radii and sizes use ThemeResource (resolved when the style is applied). Only the BasedOn of
    # a style may use StaticResource (BasedOn accepts nothing else); those targets are merged earlier.
    values = re.sub(r'BasedOn="\{StaticResource \w+\}"', "", text)
    assert not re.findall(r"\{StaticResource \w+\}", values)
    typography = _theme_text("Typography")
    for key in ("VrfPageTitleStyle", "VrfDocTitleStyle", "VrfSectionTitleStyle", "VrfSubsectionTitleStyle", "VrfBodyTextStyle", "VrfMutedTextStyle", "VrfMonoTextStyle"):
        assert f'x:Key="{key}"' in typography, key
    # The danger button carries its own state colours (a Style has no Resources) and always keeps a border in the danger colour.
    danger = text[text.index('x:Key="VrfDangerButtonStyle"'):text.index('x:Key="VrfSubtleButtonStyle"')]
    assert danger.count("VrfDangerBrush") >= 3 and "VrfDangerSoftBrush" in danger


# ---- appearance wiring -----------------------------------------------------------------------------------------------


def test_appearance_only_rewrites_palette_brushes_and_follows_the_system():
    appearance = (FRONTEND / "Infrastructure/Appearance.cs").read_text(encoding="utf-8-sig")
    assert "TokenGroups.Surface" in appearance and "TokenGroups.Control" in appearance and "TokenGroups.Popup" in appearance
    assert "TokenGroups.AccentFill" in appearance
    for old in ("ControlFillColorDefaultBrush", "FlyoutPresenterBackground", "ComboBoxDropDownBackground", "NavigationViewContentBackground"):
        assert old not in appearance, f"Appearance still rewrites the native key {old}"
    assert "SystemAppearance.HighContrast" in appearance and "SystemAppearance.TransparencyEnabled" in appearance
    assert "OnSystemChanged" in appearance
    system = (FRONTEND / "Infrastructure/SystemAppearance.cs").read_text(encoding="utf-8-sig")
    assert "ColorValuesChanged" in system and "HighContrastChanged" in system and "TryEnqueue" in system
    main = (FRONTEND / "MainWindow.xaml.cs").read_text(encoding="utf-8-sig")
    assert "SystemAppearance.Changed += OnSystemAppearanceChanged" in main and "SystemAppearance.Start(DispatcherQueue)" in main
    assert "Application.Current.RequestedTheme" not in main                  # the start-up snapshot is no longer the "follow system" source
    chrome = (FRONTEND / "Infrastructure/WindowChrome.cs").read_text(encoding="utf-8-sig")
    assert "DwmCaptionColor" in chrome and "DwmTextColor" in chrome and "DwmBorderColor" in chrome
    # the content extends into the title bar only where customization is supported (system caption buttons stay); otherwise the standard bar stays
    assert "ExtendsContentIntoTitleBar" not in chrome
    assert "AppWindowTitleBar.IsCustomizationSupported()" in main and "ExtendsContentIntoTitleBar = true" in main
    native = (FRONTEND / "Infrastructure/NativeMethods.cs").read_text(encoding="utf-8-sig")
    assert "DwmBorderColor = 34" in native and "DwmCaptionColor = 35" in native and "DwmTextColor = 36" in native


def test_registry_finds_dictionaries_by_marker_not_by_file_name():
    registry = (FRONTEND / "Infrastructure/TokenRegistry.cs").read_text(encoding="utf-8-sig")
    assert 'PaletteMarker = "VrfPaletteMarker"' in registry and 'ControlMapMarker = "VrfControlMapMarker"' in registry
    assert ".Source" not in registry
    tests_project = (FRONTEND.parent / "VideoRepublishForge.Tests/VideoRepublishForge.Tests.csproj").read_text(encoding="utf-8-sig")
    assert "Infrastructure\\TokenGroups.cs" in tests_project
