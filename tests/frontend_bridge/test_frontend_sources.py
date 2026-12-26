"""Cross-file regression for the native Frame activation failure.

Frame activates pages through generated XAML metadata, rather than directly
calling a C# constructor. Building a code-only Page succeeds but navigating to
it can terminate the process before a managed exception handler runs.
"""

from pathlib import Path
import re
import xml.etree.ElementTree as ET


def test_every_frame_navigation_target_has_xaml_activation_metadata():
    root = Path(__file__).resolve().parents[2] / "frontend/winui/VideoRepublishForge.Frontend"
    window = (root / "MainWindow.xaml.cs").read_text(encoding="utf-8-sig")
    targets = set(re.findall(r"typeof\((\w+Page)\)", window))
    assert targets
    for target in sorted(targets):
        xaml = root / "Pages" / f"{target}.xaml"
        code = root / "Pages" / f"{target}.xaml.cs"
        assert xaml.is_file(), f"Frame target {target} has no XAML activation metadata"
        assert code.is_file()
        page = ET.fromstring(xaml.read_text(encoding="utf-8-sig"))
        assert page.attrib["{http://schemas.microsoft.com/winfx/2006/xaml}Class"] == f"VideoRepublishForge.Frontend.Pages.{target}"
        source = code.read_text(encoding="utf-8-sig")
        assert re.search(rf"partial\s+class\s+{target}\s*:\s*Page", source)
        assert "InitializeComponent();" in source


def _client_methods(root: Path) -> set[str]:
    """Method names the C# pages put on the wire (string literals in request calls)."""
    methods: set[str] = set()
    pattern = re.compile(r'(?:RequestAsync|RequestWithDecisionsAsync|RequestWithRowChoicesAsync|UpdateWithRevisionAsync)\(\s*(?:[\w.]*XamlRoot,\s*)?"([a-z][a-z0-9_.]*)"')
    for source in (root / "Pages").glob("*.cs"):
        methods.update(pattern.findall(source.read_text(encoding="utf-8-sig")))
    main = (root / "MainWindow.xaml.cs").read_text(encoding="utf-8-sig")
    methods.update(pattern.findall(main))
    return methods


def test_every_method_the_pages_send_exists_on_the_host_and_in_client_capabilities():
    from subforge_app.application.production import ProductionApplicationService
    from subforge_app.application.service import SyntheticApplicationService
    from subforge_app.application.settings import MemorySettingsStore
    from subforge_app.application.workspace import WorkspaceStore

    root = Path(__file__).resolve().parents[2] / "frontend/winui/VideoRepublishForge.Frontend"
    used = _client_methods(root)
    assert {"translation.start", "documents.import_files", "api.update", "settings.update"} <= used
    production = set(ProductionApplicationService(
        settings_store=MemorySettingsStore(), workspace_store=WorkspaceStore(Path("unused.json"))).methods)
    synthetic = set(SyntheticApplicationService().methods) | {"app.activate"}
    unknown = used - production - synthetic
    assert not unknown, f"pages send methods no host serves: {sorted(unknown)}"
    client = (root.parent / "VideoRepublishForge.Contracts" / "BridgeClient.cs").read_text(encoding="utf-8-sig")
    declared = set(re.findall(r'"([a-z][a-z0-9_.]*)"', client[client.index("ClientCapabilities"):client.index("public BridgeClient(")]))
    assert used <= declared, f"BridgeClient.ClientCapabilities misses {sorted(used - declared)}"


# ---- W1 source-structure guards (docs/winui-ui-parity-plan-20261030.md section 8) --------------------------------------

_FRONTEND = Path(__file__).resolve().parents[2] / "frontend/winui/VideoRepublishForge.Frontend"
_CONTRACTS = _FRONTEND.parent / "VideoRepublishForge.Contracts"
_XAML_NS = "{http://schemas.microsoft.com/winfx/2006/xaml/presentation}"
_X_NAME = "{http://schemas.microsoft.com/winfx/2006/xaml}Name"

#: Pages that exist only for the synthetic prototype/host. They may talk about the prototype, the host and WinUI.
_SYNTHETIC_FILES = {
    "PlaceholderPage", "TranslationPage", "HostWorkspacePage", "SettingsPage", "HostSettingsPage",
}


def _frontend_sources() -> list[Path]:
    files = [*_FRONTEND.rglob("*.cs"), *_FRONTEND.rglob("*.xaml"), *_CONTRACTS.rglob("*.cs")]
    return [path for path in files if "obj" not in path.relative_to(_FRONTEND.parent).parts]


_CS_TOKEN = re.compile(r'"(?:\\.|[^"\\\n])*"|//[^\n]*|/\*.*?\*/', re.DOTALL)


def _without_comments(path: Path) -> str:
    """Source text with comments removed (string literals are kept, so their text is still checked)."""
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix == ".xaml":
        return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    return _CS_TOKEN.sub(lambda match: match.group(0) if match.group(0).startswith('"') else "", text)


def _read(*parts: str) -> str:
    return _FRONTEND.joinpath(*parts).read_text(encoding="utf-8-sig")


def test_page_roots_never_paint_an_opaque_background():
    """The background image / Acrylic sits behind the pages, so a page root must not cover it (A section 0.1)."""
    pages = sorted((_FRONTEND / "Pages").glob("*.xaml"))
    assert len(pages) >= 12
    for page in pages:
        root = ET.fromstring(page.read_text(encoding="utf-8-sig"))
        background = root.attrib.get("Background")
        assert background in (None, "Transparent"), f"{page.name} root paints {background!r} over the background material"
    declared = re.findall(r'x:Key="NavigationViewContentBackground"\s+Color="([^"]+)"', _read("Themes", "ControlMap.xaml"))
    assert declared and set(declared) == {"Transparent"}


def test_content_dialogs_are_only_created_by_the_themed_factory():
    """A ContentDialog sits in the popup layer and ignores RootGrid.RequestedTheme; only HostUi.CreateDialog fixes that."""
    offenders: dict[str, int] = {}
    for path in _frontend_sources():
        if path.suffix == ".cs":
            count = len(re.findall(r"\bnew\s+ContentDialog\b", _without_comments(path)))
            if count:
                offenders[path.name] = count
    assert offenders == {"HostUi.cs": 1}, offenders
    host_ui = _without_comments(_FRONTEND / "Infrastructure" / "HostUi.cs")
    factory = host_ui[host_ui.index("static ContentDialog CreateDialog("):]
    factory = factory[:factory.index("ApplyTheme(dialog, root)") + len("ApplyTheme(dialog, root)")]
    assert "XamlRoot = root" in factory and "DefaultButton = defaultButton" in factory
    apply = host_ui[host_ui.index("static void ApplyTheme("):]
    assert "ActualTheme" in apply and "RequestedTheme = theme" in apply


def test_real_mode_files_never_show_internal_terms():
    """Users never see the words 宿主 / WinUI / 原型 outside the synthetic pages; comments may use them."""
    checked = 0
    for path in _frontend_sources():
        if path.name.split(".")[0] in _SYNTHETIC_FILES:
            continue
        checked += 1
        text = _without_comments(path)
        for word in ("宿主", "WinUI", "原型"):
            assert word not in text, f"{path.relative_to(_FRONTEND.parent)} shows the internal term {word!r} to users"
    assert checked > 30


def test_window_title_is_the_product_name_until_the_host_kind_is_known():
    xaml = ET.fromstring(_read("MainWindow.xaml"))
    assert xaml.attrib["Title"] == "VideoRepublishForge"
    code = _read("MainWindow.xaml.cs")
    assert 'ProductTitle = "VideoRepublishForge"' in code
    # The synthetic suffix is added only for a prototype without a bridge or after the handshake says the host is synthetic.
    assert code.count("SyntheticTitleSuffix") >= 3
    assert "Nav.SettingsItem" in code and 'Content = "设置"' in code


def test_project_carries_product_metadata_without_renaming_the_executable():
    project = ET.fromstring(_read("VideoRepublishForge.Frontend.csproj"))
    properties = {child.tag: (child.text or "") for group in project.findall("PropertyGroup") for child in group}
    assert properties["Product"] == "VideoRepublishForge"
    assert properties["AssemblyTitle"] == "VideoRepublishForge"
    assert properties["Version"]
    # subforge_app/frontend_launch.py and --winui-executable depend on this file name.
    assert properties["AssemblyName"] == "VideoRepublishForge.Frontend"


def test_window_has_the_product_minimum_size():
    math = _read("Infrastructure", "AppearanceMath.cs")
    assert "MinClientWidth = 800" in math and "MinClientHeight = 620" in math
    chrome = _read("Infrastructure", "WindowChrome.cs")
    assert "PreferredMinimumWidth" in chrome and "PreferredMinimumHeight" in chrome
    main = _read("MainWindow.xaml.cs")
    assert main.count("ApplyMinimumSize") >= 3  # at start, after loading, and when the DPI scale changes
    assert "MinOuterPhysicalSize" in main      # the saved window placement is fitted against the same minimum


def test_closing_the_window_asks_about_unsaved_terms_drafts():
    main = _read("MainWindow.xaml.cs")
    terms = _read("Pages", "TermsPage.xaml.cs")
    assert re.search(r"public\s+bool\s+HasUnsavedDraft\s*=>\s*_tables\.Any\(", terms)
    assert re.search(r"_termsPage\?\.HasUnsavedDraft", main)          # TermsPage.HasUnsavedDraft, read from the cached page
    assert "_termsPage = terms" in main                               # remembered when the page is shown
    closing = main[main.index("OnHostWindowClosing(AppWindow"):]
    assert "DescribeUnsavedEdits()" in closing[:closing.index("app.busy")]


def test_stop_commands_bypass_the_busy_gate():
    kit = _read("Infrastructure", "PageKit.cs")
    assert "static async Task<bool> RunImmediate(Func<Task> command, Action<string> onFailure" in kit
    speech = _read("Pages", "SpeechPage.xaml.cs")
    stop = speech[speech.index("private async void OnStopClick"):]
    stop = stop[:stop.index("OnImportClick")]
    assert "PageKit.RunImmediate" in stop and "RunAsync(" not in stop
    assert "speech.stop" in stop


def test_speech_page_keeps_unsaved_parameter_edits_when_shown_again():
    speech = _read("Pages", "SpeechPage.xaml.cs")
    reload = speech[speech.index("// Coming back to this page must not throw away parameter edits"):]
    reload = reload[:reload.index('ApplySnapshot(await App.Bridge.RequestAsync("speech.state"')]
    assert "CollectChanges().Count" in reload and 'RequestAsync("speech.get_params"' in reload
    assert reload.index("CollectChanges().Count") < reload.index('RequestAsync("speech.get_params"')
    assert "ParamRules.ShouldReload(unsaved > 0, _running)" in reload       # the rule is one tested function


def test_online_cancel_and_discard_is_not_a_primary_command():
    """Pause / stop / retry are the buttons of the selection; "取消并丢弃" (not recoverable) is an item of the "更多" menu, danger-coloured."""
    page = ET.fromstring(_read("Pages", "OnlinePage.xaml"))
    queue_bar = next(panel for panel in page.iter() if panel.tag.endswith("WrapPanel")
                     and any(child.attrib.get(_X_NAME) == "PauseResumeButton" for child in panel))
    primary = {child.attrib.get(_X_NAME) for child in queue_bar}
    assert {"PauseResumeButton", "SuspendButton", "RetryButton", "MoreButton"} <= primary and "CancelButton" not in primary
    menu = next(element for element in page.iter(f"{_XAML_NS}MenuFlyout") if element.attrib.get(_X_NAME) == "TaskMenu")
    items = {child.attrib.get(_X_NAME): child for child in menu if child.attrib.get(_X_NAME)}
    assert "CancelButton" in items and "VrfDangerForegroundBrush" in items["CancelButton"].attrib["Foreground"]
    assert "VrfDangerForegroundBrush" in items["RemoveCacheButton"].attrib["Foreground"]
    # the menu is the one of the "更多" button and of every row's "…" (code), and the cancel keeps its confirmation
    assert "MoreButton.Flyout = TaskMenu;" in _read("Pages", "OnlinePage.xaml.cs")
    code = _read("Pages", "OnlinePage.Queue.cs")
    confirm = code[code.index("private async void OnCancelTaskClick"):]
    assert "ShowAsync() == ContentDialogResult.Primary" in confirm[:confirm.index("private async void OnDetailsClick")]   # the confirmation stays


def test_submission_snapshots_are_handled_on_their_edge_not_their_level():
    page = _read("Pages", "SubmissionPage.xaml.cs")
    assert "_edge.CategoriesRefreshFinished(" in page and "_edge.DraftsNoticeChanged(" in page
    assert 'StartsWith("已加载")' not in page                       # the old level check re-applied the options on every snapshot
    assert "FirstUnusedLanguage(" in page
    assert '_options.Strings("browsers")' in page
    assert "ApplyOptions(keepUnsavedEdits: true)" in page
    reload = page[page.index("private async Task ReloadOptionsAsync"):]
    reload = reload[:reload.index("\n    }")]
    assert "ApplyCategoryOptions()" in reload and "ApplyOptions(" not in reload


def test_translation_file_list_separates_opening_from_ticking():
    xaml = _read("Pages", "TranslationWorkspacePage.xaml")
    assert re.search(r'<ListView x:Name="DocumentList"[^>]*SelectionMode="Single"', xaml)
    assert "CheckedState" in xaml and "CheckName" in xaml                         # a CheckBox in the row template
    code = _read("Pages", "TranslationWorkspacePage.xaml.cs")
    parity = _read("Pages", "TranslationWorkspacePage.Parity.cs")
    assert "keepSelected.Insert(0, _current)" not in code                         # the open file is no longer forced into the batch
    assert "DocumentList.SelectedItems" not in code + parity
    assert "SelectedDocuments()" not in code + parity
    assert "DocumentSelection.BatchTargets(_shown" in parity


def test_translation_page_has_no_command_bar_and_the_export_folder_entry_has_a_fixed_text():
    xaml = ET.fromstring(_read("Pages", "TranslationWorkspacePage.xaml"))
    assert not list(xaml.iter(f"{_XAML_NS}CommandBar")) and not list(xaml.iter(f"{_XAML_NS}AppBarButton"))
    folder = next(element for element in xaml.iter() if element.attrib.get(_X_NAME) == "FolderButton")
    assert folder.tag == f"{_XAML_NS}MenuFlyoutSubItem" and folder.attrib["Text"] == "导出目录"
    assert any(element.attrib.get(_X_NAME) == "FilesToggle" for element in xaml.iter())
    sources = "".join(path.read_text(encoding="utf-8-sig") for path in (_FRONTEND / "Pages").glob("TranslationWorkspacePage*.cs"))
    assert "FolderButton.Text" not in sources and "FolderButton.Label" not in sources    # the path only goes into the tool tip and a shortened line
    assert "ToolTipService.SetToolTip(FolderButton" in sources


def test_translation_page_is_one_surface_with_the_planned_regions_and_the_primary_action_in_the_status_bar():
    xaml = _read("Pages", "TranslationWorkspacePage.xaml")
    root = ET.fromstring(xaml)
    names = {element.attrib.get(_X_NAME) for element in root.iter()}
    # header import, left pane, doc title row with the video capsule, the row operations menu, table, check dialog, status bar, log drawer
    for expected in ("ImportButton", "FilePane", "FilterButton", "BatchBar", "TitleText", "LinkButton", "MoreRowsButton", "RowList", "TableHeader",
                     "CheckOverlay", "CheckDialog", "Check", "StatusBar", "Log", "StartMain", "SelectAllButton", "StopButton", "TaskMenuButton",
                     "EmptyPage", "EditorBar"):
        assert expected in names, expected
    assert "<controls:WorkspaceStatusBar" in xaml and "<controls:LogViewer" in xaml and "<controls:CheckPanel" in xaml
    # the primary action is the one accent button of the workspace besides small flyout buttons; the scope is in its text
    accent = [element.attrib.get(_X_NAME) for element in root.iter(f"{_XAML_NS}Button") if "VrfAccentButtonStyle" in element.attrib.get("Style", "")]
    assert "StartMain" in accent and "SelectAllButton" not in accent
    code = _read("Pages", "TranslationWorkspacePage.xaml.cs")
    assert "PrimaryActions.For(" in code and "StartText.Text = _primary.Text" in code
    assert "ScopeMenu" not in xaml and "OnScopeClick" not in code and "_scope" not in code
    select_all = next(element for element in root.iter() if element.attrib.get(_X_NAME) == "SelectAllButton")
    pane = next(element for element in root.iter() if element.attrib.get(_X_NAME) == "PaneGrid")
    assert select_all in list(pane) and select_all.attrib.get("Visibility", "Visible") == "Visible"
    assert select_all.attrib["Click"] == "OnSelectAllClick" and "DocumentSelection.ToggleAll(_shown" in code
    assert "TranslateScope.All" not in code and "TranslateScope.Auto" not in code
    # the row menu and the shortcuts
    assert "<ListView.ContextFlyout>" in xaml and 'x:Name="RowMenu"' in xaml
    for chord in ("KeyChords.MergeRows", "KeyChords.Retranslate", "KeyChords.Delete", "KeyChords.EditRow", "KeyChords.OpenRow", "KeyChords.Open", "KeyChords.Find"):
        assert chord in code, chord
    # narrow window: the file pane is a drawer (a scrim closes it, Esc closes it)
    assert "PaneScrim" in xaml and "VrfCompactContentWidth" in code and "SetDrawer(" in code and "VirtualKey.Escape" in code


def test_translation_rows_load_by_the_host_cursor_without_pages():
    rows = _read("Pages", "TranslationWorkspacePage.Rows.cs")
    assert "IncrementalRows<WorkspaceRow>" in rows and "_window.Cursor" in rows and "TryAppend(" in rows and "TryPrepend(" in rows
    assert "JumpToRowAsync" in rows and "RefreshRange(" in rows
    assert "PageRows" in _read("Pages", "TranslationWorkspacePage.xaml.cs")               # the request size only, never an offset multiple
    for text in (rows, _read("Pages", "TranslationWorkspacePage.xaml.cs"), _read("Pages", "TranslationWorkspacePage.Parity.cs")):
        assert "_backOffsets" not in text and "OnNextClick" not in text and "_nextOffset" not in text
    xaml = _read("Pages", "TranslationWorkspacePage.xaml")
    assert 'x:Name="NextButton"' not in xaml and "上一页" not in xaml and "下一页" not in xaml
    assert "ItemsUpdatingScrollMode" in xaml              # rows added above the window keep the view where it is


def test_pause_of_files_is_an_interrupt_like_stop():
    parity = _read("Pages", "TranslationWorkspacePage.Parity.cs")
    pause = parity[parity.index("private async void OnPauseClick"):]
    pause = pause[:pause.index("private async Task RetryCheckpointAsync")]
    assert "PageKit.RunImmediate" in pause and "RunAsync(" not in pause and "translation.pause" in pause


def test_the_check_is_a_modal_layer_with_counts_columns_and_an_add_form():
    assert not (_FRONTEND / "Pages" / "SubtitleCheckDialog.cs").exists()
    panel = _read("Controls", "CheckPanel.xaml")
    code = _read("Controls", "CheckPanel.xaml.cs")
    assert "<SelectorBar" in panel and panel.count("<ListView ") == 3 and "字幕编号" in panel and "重复词" in panel and "疑似拼写" in panel
    assert "SetHeader(" in code and "terms.list" in code and "更新已有项" in code and "（不使用建议）" in code
    assert 'table == "glossary" && target.Length == 0' in code or '_addTable == "glossary" && target.Length == 0' in code    # Q4: blocked in this form
    page = _read("Pages", "TranslationWorkspacePage.Parity.cs")
    assert "Check.OpenAsync(" in page and "CheckOverlay.Visibility = Visibility.Visible" in page
    jump = page[page.index("private async Task JumpFromCheckAsync"):]
    assert jump.index("CloseCheckPanel()") < jump.index("JumpToRowAsync(")                       # the layer covers the table, so it closes first
    assert code.count("ShowAsync") == 1                                                          # the only dialog is the dictionary picker
    assert "SplitView" not in _read("Pages", "TranslationWorkspacePage.xaml")                    # a page layer, not a side pane (Qt: a dialog)


def test_terms_page_uses_the_draft_logic_the_virtualized_table_and_follows_the_translation():
    page = _read("Pages", "TermsPage.xaml.cs")
    assert "new TermDraftTable(" in page and "new TermTableView(" in page and "PageSize" not in page and "StageChunk" in page
    view = _read("Controls", "TermTableView.xaml")
    assert "List.ItemsSource = table.Visible" in _read("Controls", "TermTableView.xaml.cs") and '<ListView x:Name="List"' in view
    assert "上一页" not in view and "下一页" not in view and "ItemsStackPanel" not in view          # the default virtualizing panel, no pages
    assert 'GotFocus="OnListGotFocus"' in view                                                   # any cell selects its row
    # the prompt settings moved here, saved through the complete settings transaction
    assert "提示词设置" in page and "HostSettings.UpdateAsync(changes)" in page and "_prompt.Glossary" in page and "_prompt.Nouns" in page
    for key in ("use_glossary", "use_proper_nouns", "glossary_mode", "glossary_prompt_similarity", "glossary_prompt_min_matching_chars",
                "proper_noun_prompt_similarity", "proper_noun_prompt_min_matching_chars"):
        assert f'"{key}"' in page, key
        assert f'"{key}"' not in _read("Pages", "ProductSettingsPage.xaml.cs"), f"{key} is still a field of the settings page"
    assert 'IntField("glossary_prompt_min_matching_chars", "最小匹配字数", 0, 50' in page
    # the edit lock follows the translation, the unsaved marker is on the tab and on the navigation item
    assert 'GetString() != "tasks.changed"' in page and "EventReceived += OnHostEvent" in page and "EventReceived -= OnHostEvent" in page
    assert "SetTermsDraftBadge(" in page and "InfoBadge" in _read("MainWindow.xaml.cs") and 'x:Name="SettingsNavigationItem"' in _read("MainWindow.xaml")


def test_every_control_is_used_by_a_page():
    """No dead control: each Controls/*.xaml class is named by a page, the shell or another control that is reachable from them."""
    controls = {path.name[: -len(".xaml")]: path for path in (_FRONTEND / "Controls").glob("*.xaml")}
    texts = {}
    for name, path in controls.items():
        code = path.with_name(path.name + ".cs")
        texts[name] = path.read_text(encoding="utf-8-sig") + (code.read_text(encoding="utf-8-sig") if code.exists() else "")
    roots = "".join(path.read_text(encoding="utf-8-sig") for pattern in ("Pages/*.xaml", "Pages/*.cs", "MainWindow.xaml", "MainWindow.xaml.cs")
                    for path in _FRONTEND.glob(pattern))
    reached: set[str] = set()
    pending = [name for name in controls if re.search(rf"\b{name}\b", roots)]
    while pending:
        name = pending.pop()
        if name in reached:
            continue
        reached.add(name)
        pending.extend(other for other in controls if other not in reached and re.search(rf"\b{other}\b", texts[name]))
    assert set(controls) == reached, f"unused controls: {sorted(set(controls) - reached)}"
    # the subtitle header and its drag grips are the real table's header; the editing row control stays with the synthetic prototype page
    assert "SubtitleHeaderControl" in _read("Pages", "TranslationWorkspacePage.xaml") and "ColumnResizeGrip" in _read("Controls", "SubtitleHeaderControl.xaml")
    assert "SubtitleRowControl" in _read("Pages", "TranslationPage.xaml")


# ---- W3 shared widgets (docs/winui-ui-parity-plan-20261030.md section 3.4) ---------------------------------------------

#: The seven pages of the real mode and how each one builds its header.
_REAL_PAGES = {
    "TranslationWorkspacePage": "xaml", "SpeechPage": "xaml", "OnlinePage": "xaml",
    "SubmissionPage": "code", "ProductSettingsPage": "code",
}

#: Logic classes that must stay free of UI types, because the tests project links them as plain source.
_PURE_LOGIC = ("NoticeCenter", "LogBuffer", "StateMap", "LayoutMath", "KeyChord", "IconMap", "HostNotices", "DocumentLabels",
               "ParamRules", "QueueText", "SettingsNavModel", "ComponentRows", "ProviderRules")

_HEADER_DESCRIPTION_LIMIT = 60


def test_no_pivot_is_left_anywhere_in_the_front_end():
    """Page sub-navigation is a SelectorBar (14 px text, 3 px accent indicator); a Pivot headline is bigger than the page title."""
    offenders = []
    for path in _frontend_sources():
        if path.suffix in (".cs", ".xaml"):
            if path.parent.name == "Themes":
                continue                                # resource keys of the library control may stay
            if re.search(r"\bPivot(Item)?\b", _without_comments(path)):
                offenders.append(path.name)
    assert not offenders, offenders
    for page in ("SpeechPage", "OnlinePage"):
        xaml = _read("Pages", f"{page}.xaml")
        assert "<SelectorBar" in xaml and "TabBar" in xaml
        assert "new TabSwitcher(TabBar" in _read("Pages", f"{page}.xaml.cs")
    submission = _read("Pages", "SubmissionPage.xaml.cs")
    assert "SelectorBar _workspaceViews = new()" in submission
    assert "_workspaceViews.SelectionChanged +=" in submission
    assert "TabSwitcher.Build(" in _read("Pages", "TermsPage.xaml.cs")


def test_every_real_page_starts_with_the_shared_page_header_and_a_one_line_description():
    for page, how in _REAL_PAGES.items():
        if how == "xaml":
            xaml = _read("Pages", f"{page}.xaml")
            assert "<controls:PageHeader" in xaml, page
            assert "VrfPageTitleStyle" not in xaml, f"{page} still hand-writes its title"
            descriptions = re.findall(r'<controls:PageHeader\b[^>]*?\bDescription="([^"]*)"', xaml, flags=re.DOTALL)
        else:
            code = _without_comments(_FRONTEND / "Pages" / f"{page}.xaml.cs")
            assert re.search(r'\bHeader\(\s*"', code), page
            assert 'Title("' not in code and "VrfPageTitleStyle" not in code, f"{page} still hand-writes its title"
            descriptions = re.findall(r'\bHeader\(\s*"[^"]+",\s*"([^"]*)"', code)
        assert descriptions, f"{page}: no header description found"
        for text in descriptions:
            assert len(text) <= _HEADER_DESCRIPTION_LIMIT, f"{page}: header description has {len(text)} characters: {text}"
    # The translation page is called "字幕翻译" (the navigation item stays "翻译", as in Qt).
    assert 'Title="字幕翻译"' in _read("Pages", "TranslationWorkspacePage.xaml")


def test_header_widget_keeps_one_line_and_moves_long_text_into_help():
    header = _read("Controls", "PageHeader.xaml")
    assert 'x:Name="DescriptionText"' in header and 'MaxLines="1"' in header and 'TextTrimming="CharacterEllipsis"' in header
    assert "VrfPageHeaderStyle" in header and "HelpButton" in header
    code = _read("Controls", "PageHeader.xaml.cs")
    assert "HelpText" in code and "ToolTipService.SetToolTip(DescriptionText" in code and "HeaderActionsBelow" in code


def test_rows_wrap_instead_of_clipping_in_a_narrow_window():
    kit = _read("Infrastructure", "PageKit.cs")
    assert re.search(r"public static WrapPanel Row\(params UIElement\[\] children\)", kit)
    assert "StackPanel Row(" not in kit
    for page in ("SpeechPage", "OnlinePage"):
        # A row of controls is a WrapPanel or a Grid. A horizontal StackPanel is allowed only as the face (icon + text) of a button.
        root = ET.fromstring(_read("Pages", f"{page}.xaml"))
        parents = {child: parent for parent in root.iter() for child in parent}
        for panel in root.iter(f"{_XAML_NS}StackPanel"):
            if panel.attrib.get("Orientation") == "Horizontal":
                assert parents[panel].tag.rsplit("}", 1)[-1] in {"Button", "ToggleButton", "DropDownButton", "SplitButton"}, \
                    f"{page}: a horizontal StackPanel outside a button would clip in a narrow window"
    panel = _read("Controls", "WrapPanel.cs")
    assert "WrapLayout.Arrange(" in panel and "Visibility.Collapsed" in panel


def test_stop_and_cancel_commands_use_the_immediate_path_on_every_page():
    online = _read("Pages", "OnlinePage.Queue.cs")
    assert 'InterruptSelectedAsync("online.suspend"' in online and 'InterruptSelectedAsync("online.cancel"' in online
    interrupt = online[online.index("private async Task InterruptSelectedAsync"):]
    interrupt = interrupt[:interrupt.index("\n    }\n")]
    assert "PageKit.RunImmediate" in interrupt and "RunAsync(" not in interrupt
    availability = online[online.index("private void UpdateMenuItems"):]
    assert "SuspendButton.IsEnabled = connected &&" in availability and "CancelButton.IsEnabled = connected &&" in availability
    # cancelling a parse is an interrupt too
    page = _read("Pages", "OnlinePage.xaml.cs")
    cancel = page[page.index("private async Task CancelParseAsync"):]
    assert "PageKit.RunImmediate" in cancel[:cancel.index("\n    }\n")] and 'online.cancel_parse' in cancel[:cancel.index("\n    }\n")]
    translation = _read("Pages", "TranslationWorkspacePage.xaml.cs")
    stop = translation[translation.index("private async void OnStopClick"):]
    stop = stop[:stop.index("private void ApplyTask")]
    assert "PageKit.RunImmediate" in stop and "RunAsync(" not in stop and "tasks.cancel" in stop


def test_destructive_buttons_use_the_danger_style_with_an_icon_and_a_verb():
    kit = _read("Infrastructure", "PageKit.cs")
    danger = kit[kit.index("public static Button Danger("):]
    danger = danger[:danger.index("    }\n")]
    assert "VrfDangerButtonStyle" in danger and "IconBinding.Glyph(iconName" in danger and 'iconName = "Delete"' in kit and "AutomationProperties.SetName" in danger
    terms = _read("Pages", "TermsPage.xaml.cs")
    # Qt's preset buttons are four plain buttons: 新建 / 复制 / 重命名 / 删除 (the delete asks first, in its handler, but is not drawn in the danger style)
    assert 'Btn("删除"' in terms and 'Danger("删除"' not in terms
    assert 'ConfirmAsync(XamlRoot, "删除术语预设？"' in terms
    submission = _read("Pages", "SubmissionPage.xaml.cs")
    assert 'Danger("移除稿件"' in submission and 'Danger("删除草稿"' in submission
    # A delete that is not confirmed first must not exist: every danger button here asks (ConfirmAsync) in its handler.
    assert 'ConfirmAsync(XamlRoot, "移除这个稿件？"' in submission and 'ConfirmAsync(XamlRoot, "删除草稿？"' in submission


def test_pure_logic_classes_have_no_ui_types_and_are_linked_into_the_tests():
    tests = _FRONTEND.parent / "VideoRepublishForge.Tests"
    project = (tests / "VideoRepublishForge.Tests.csproj").read_text(encoding="utf-8-sig")
    for name in _PURE_LOGIC:
        source = _without_comments(_FRONTEND / "Infrastructure" / f"{name}.cs")
        assert "Microsoft.UI" not in source and "Windows." not in source, f"{name}.cs uses a UI type"
        assert f"Infrastructure\\{name}.cs" in project, f"{name}.cs is not linked into the tests project"
    for test in ("NoticeCenterTests", "LogBufferTests", "StateMapTests", "LayoutMathTests", "KeyChordTests", "MotionDecorationTests",
                 "IconMapTests", "HostNoticesTests", "DocumentLabelsTests", "IncrementalRowsTests", "TermDraftTableTests",
                 "ParamRulesTests", "QueueRowsTests", "SettingsNavModelTests", "ComponentRowsTests", "ProviderRulesTests"):
        assert (tests / f"{test}.cs").is_file(), test
    # the view-model logic of the translation and terms pages is linked too, and carries no WinUI type either
    for name in ("IncrementalRows", "TermDraftTable", "QueueRows"):
        source = _without_comments(_FRONTEND / "ViewModels" / f"{name}.cs")
        assert "Microsoft.UI" not in source and "Windows." not in source, f"{name}.cs uses a UI type"
        assert f"ViewModels\\{name}.cs" in project, f"{name}.cs is not linked into the tests project"


def test_shared_widgets_exist_and_the_shell_hosts_the_notices():
    for name in ("PageHeader", "SettingRow", "StatusBadge", "EmptyState", "NoticeHost", "WorkspaceStatusBar", "LogViewer"):
        assert (_FRONTEND / "Controls" / f"{name}.xaml").is_file() and (_FRONTEND / "Controls" / f"{name}.xaml.cs").is_file(), name
    for name in ("WrapPanel", "AnimatedVisibility"):
        assert (_FRONTEND / "Controls" / f"{name}.cs").is_file(), name
    for name in ("KeyboardMap", "TabSwitcher"):
        assert (_FRONTEND / "Infrastructure" / f"{name}.cs").is_file(), name
    window = ET.fromstring(_read("MainWindow.xaml"))
    notice_hosts = [element for element in window.iter() if element.tag.endswith("NoticeHost")]
    assert len(notice_hosts) == 1 and notice_hosts[0].attrib[_X_NAME] == "Notices"
    assert "public Controls.NoticeHost Notifier => Notices;" in _read("MainWindow.xaml.cs")


def test_animated_visibility_respects_reduce_motion_without_touching_the_page_transition():
    animation = _read("Controls", "AnimatedVisibility.cs")
    assert "PrototypeSettings.ReduceMotion" in animation and "Motion.RegisterDecoration(" in animation
    assert "BeginTransition" not in animation                      # the page transition owns that single slot
    motion = _read("Infrastructure", "MotionPreference.cs")
    assert "FinishDecorations()" in motion and "public void BeginTransition(Action finish)" in motion and "public void FinishTransition()" in motion


def test_status_badge_always_shows_text_and_a_glyph_and_names_itself_for_screen_readers():
    xaml = _read("Controls", "StatusBadge.xaml")
    assert 'x:Name="GlyphIcon"' in xaml and 'x:Name="LabelText"' in xaml
    for kind in ("Running", "Paused", "Completed", "Failed", "NeedsCheck"):
        assert f'<VisualState x:Name="{kind}">' in xaml
    assert "StateMap.AutomationName(" in _read("Controls", "StatusBadge.xaml.cs")


# ---- W4 / W5: icons, brand and the shell (docs/winui-ui-parity-plan-20261030.md sections 3.5, 4) -----------------------------

def _nav_items() -> list[ET.Element]:
    window = ET.fromstring(_read("MainWindow.xaml"))
    return [element for element in window.iter(_XAML_NS + "NavigationViewItem")]


def _page_for_body() -> str:
    code = _without_comments(_FRONTEND / "MainWindow.xaml.cs")
    start = code.index("internal static Type PageFor(string tag)")
    return code[start:code.index("private void ShowTag(", start)]


def test_every_navigation_tag_is_mapped_by_the_single_page_for():
    """One tag to page mapping: PageFor. The selection handler and the reselection after the handshake both go through ShowTag."""
    tags = [item.attrib["Tag"] for item in _nav_items() if "Tag" in item.attrib]
    assert tags == ["translation", "speech", "online", "submission", "settings"]
    body = _page_for_body()
    for tag in [*tags, "settings"]:
        assert re.search(rf'"{tag}"\s*(=>|when)', body), f"PageFor does not map {tag}"
    code = _without_comments(_FRONTEND / "MainWindow.xaml.cs")
    assert code.count("internal static Type PageFor(") == 1
    # no second mapping: apart from PageFor, no page type is chosen from a tag
    outside = code.replace(body, "")
    assert not re.search(r"tag\s*==\s*\"(translation|speech|online|submission|terms|components)\"", outside)
    selection = code[code.index("private async void OnNavSelectionChanged"):]
    selection = selection[:selection.index("\n    }\n")]
    assert "ShowTag(" in selection and "typeof(" not in selection
    assert "ShowTag(SelectedTag()" in code and "ContentFrame.Tag = null;" in code
    assert 'settingsItem.Tag = "settings"' in code
    # the tags also key the icon map
    icon_map = _read("Infrastructure", "IconMap.cs")
    for tag in [*tags, "settings"]:
        assert f'["{tag}"] = LineIconKind.' in icon_map, tag


def test_actions_in_the_footer_are_not_pages_and_have_no_tag():
    items = {item.attrib.get(_X_NAME): item for item in _nav_items() if _X_NAME in item.attrib}
    assert items["ThemeItem"].attrib["SelectsOnInvoked"] == "False" and "Tag" not in items["ThemeItem"].attrib
    assert "NoticesItem" not in items                                                            # Qt has no recent-notices entry
    assert 'args.InvokedItemContainer == ThemeItem' in _read("MainWindow.xaml.cs")
    window = ET.fromstring(_read("MainWindow.xaml"))
    assert items["SettingsNavigationItem"].attrib["Tag"] == "settings"


def test_navigation_pane_keeps_its_text_down_to_the_minimum_window_width():
    window = ET.fromstring(_read("MainWindow.xaml"))
    nav = next(window.iter(_XAML_NS + "NavigationView"))
    assert nav.attrib["OpenPaneLength"] == "184"
    assert nav.attrib["ExpandedModeThresholdWidth"] == "760" and float(nav.attrib["ExpandedModeThresholdWidth"]) < 800
    assert nav.attrib["CompactModeThresholdWidth"] == "640"
    assert nav.attrib["DisplayModeChanged"] == "OnNavDisplayModeChanged" and nav.attrib["IsPaneToggleButtonVisible"] == "False"
    code = _without_comments(_FRONTEND / "MainWindow.xaml.cs")
    assert "Nav.IsPaneToggleButtonVisible = Nav.DisplayMode != NavigationViewDisplayMode.Expanded;" in code
    resources = {element.attrib[_X_KEY]: "".join(element.itertext()).strip() for element in nav.iter() if _X_KEY in element.attrib}
    assert resources["NavigationViewContentGridBorderThickness"] == "0" and resources["NavigationViewContentGridCornerRadius"] == "0"
    # the minimum window (800 wide) is above the expanded threshold, so the pane is always expanded at the minimum
    assert "800" in _read("Infrastructure", "WindowChrome.cs")


_X_KEY = "{http://schemas.microsoft.com/winfx/2006/xaml}Key"


def test_ctrl_number_shortcuts_come_from_the_keyboard_map_with_tool_tips():
    code = _without_comments(_FRONTEND / "MainWindow.xaml.cs")
    assert 'PageTags = { "translation", "speech", "online", "submission", "settings" }' in code
    assert "KeyChords.Page(i + 1)" in code and "KeyboardMap.Bind(RootGrid, \"shell\"" in code
    assert "ToolTipService.SetToolTip(item, KeyboardMap.Hint(label, chord))" in code


def test_the_theme_switch_cycles_four_material_states_and_saves_through_the_settings_transaction():
    code = _without_comments(_FRONTEND / "MainWindow.xaml.cs")
    body = code[code.index("private async Task CycleThemeAsync()"):]
    body = body[:body.index("private async void OnNavSelectionChanged")]
    assert "ElementTheme.Light => ElementTheme.Dark, ElementTheme.Dark => ElementTheme.Default, _ => ElementTheme.Light" in body
    assert "AppearanceMath.NextQuickState(" in body   # connected: dark/light x Mica/Acrylic in one settings transaction
    assert '["theme"] = theme, ["winui_background_mode"] = mode' in body and "HostSettings.UpdateAsync(new Dictionary<string, object?>" in body
    assert body.index("HostSettings.UpdateAsync") < body.index("ApplyTheme(saved.Str(\"theme\")")   # applied from the host's answer
    assert "_themeBusy" in body and "catch (Exception ex)" in body and "主题没有改变" in body
    update = code[code.index("private void UpdateThemeItem()"):]
    update = update[:update.index("\n    }\n")]
    for icon in ("Brightness", "QuietHours", "Monitor"):
        assert f'"{icon}"' in update


def test_quick_theme_flushes_pending_appearance_and_tracks_acrylic_separately():
    code = _without_comments(_FRONTEND / "MainWindow.xaml.cs")
    body = code[code.index("private async Task CycleThemeAsync()"):]
    body = body[:body.index("private async void OnNavSelectionChanged")]
    assert "settings.HasPendingSave" in body and "await settings.FlushAsync()" in body
    assert body.index("await settings.FlushAsync()") < body.index("AppearanceMath.NextQuickState(")
    assert "外观设置尚未保存" in body

    material = code[code.index("public bool SetMaterial(string kind)"):]
    material = material[:material.index("public void SetBackgroundImage")]
    assert 'var acrylicActive = active && kind == "acrylic";' in material
    assert "_acrylicActive = active;" not in material


def test_hand_off_notices_belong_to_the_shell_and_the_pages_do_not_subscribe_to_them():
    for page in ("SpeechPage", "OnlinePage"):
        text = _without_comments(_FRONTEND / "Pages" / f"{page}.xaml.cs")
        assert "speech.handoff" not in text and "online.notice" not in text, page
    window = _without_comments(_FRONTEND / "MainWindow.xaml.cs")
    handler = window[window.index("private void OnHostEvent(JsonElement message)"):]
    handler = handler[:handler.index("private bool HasUnsubmittedDrafts")]
    assert "HostNotices.IsNoticeEvent(eventName)" in handler and "HostNotices.FromEvent(eventName, payload, NavigateTo)" in handler
    assert "Notices.Post(notice.Id, notice.Severity, notice.Message, notice.Title, notice.ActionText, notice.Action)" in handler
    assert handler.index("Notices.Post") < handler.index("NavigateTo(target)"), "the notice goes up before the automatic page switch"


def test_the_page_transition_slides_up_and_is_suppressed_for_reduced_motion():
    code = _without_comments(_FRONTEND / "MainWindow.xaml.cs")
    body = code[code.index("private void Navigate(Type page, object? parameter)"):]
    body = body[:body.index("private void ApplyWindowIcon()")]
    assert "PrototypeSettings.ReduceMotion" in body and "new SuppressNavigationTransitionInfo()" in body
    assert "new SlideNavigationTransitionInfo { Effect = SlideNavigationTransitionEffect.FromBottom }" in body
    assert "Storyboard" not in code and "DoubleAnimation" not in code
    # the motion preference interface the editing-state tests use is untouched
    motion = _read("Infrastructure", "MotionPreference.cs")
    assert "public void BeginTransition(Action finish)" in motion and "public void FinishTransition()" in motion
    assert "PrototypeSettings.Motion.FinishTransition();" in body


def test_hand_off_events_are_documented_with_the_notice_fields_in_the_protocol_resources():
    protocol = Path(__file__).resolve().parents[2] / "resources" / "frontend_protocol"
    readme = (protocol / "README.md").read_text(encoding="utf-8")
    for field in ("`severity`", "`page`", "`id`", "`cost`"):
        assert field in readme
    assert "Hand-off notices (C-H06)" in readme
    lines = [line for line in (protocol / "valid-messages.jsonl").read_text(encoding="utf-8").splitlines() if '"event"' in line]
    for event in ("speech.handoff", "online.notice"):
        sample = [line for line in lines if f'"event":"{event}"' in line]
        assert len(sample) == 1 and all(f'"{field}"' in sample[0] for field in ("severity", "page", "id", "cost")), event


# ---- W7: the speech and online workspaces (docs/winui-ui-parity-plan-20261030.md section 5, appendix C) ---------------------

def _xaml_names(xaml: str, tag: str) -> list[str]:
    root = ET.fromstring(xaml)
    return [element.attrib.get(_X_NAME, "") for element in root.iter(f"{_XAML_NS}{tag}")]


def test_speech_page_is_one_workspace_with_one_accent_button_that_names_its_scope():
    xaml = _read("Pages", "SpeechPage.xaml")
    root = ET.fromstring(xaml)
    items = [item.attrib["Text"] for item in root.iter(f"{_XAML_NS}SelectorBarItem")]
    assert items == ["视频转录", "文本生成字幕"]
    header = next(element for element in root.iter() if element.tag.endswith("PageHeader"))
    actions = next(child for child in header if child.tag.endswith("PageHeader.Actions"))
    assert any(item.attrib.get(_X_NAME) == "AddButton" for item in actions.iter())                                   # "添加媒体…" is the header's action
    # the workspace parts: queue + item panel, the parameter pane in a SplitView, the shared log and status bar
    for needed in ("SplitView", "WorkspaceStatusBar", "EmptyState", "StatusBadge"):
        assert f"<controls:{needed}" in xaml or f"<{needed}" in xaml, needed
    assert _xaml_names(xaml, "SplitView") == ["QueueSplit", "AlignSplit"]
    # Exactly one accent button outside the templates and the empty states: the start button, in the status bar's action slot.
    templates = {id(node) for template in root.iter(f"{_XAML_NS}DataTemplate") for node in template.iter()}
    accent = [button.attrib.get(_X_NAME) for button in root.iter(f"{_XAML_NS}Button")
              if "VrfAccentButtonStyle" in button.attrib.get("Style", "") and id(button) not in templates]
    assert accent == ["StartButton"]
    slot = next(element for element in root.iter() if element.tag.endswith("WorkspaceStatusBar.PrimaryAction"))
    assert {"StartButton", "StopButton"} <= {child.attrib.get(_X_NAME) for child in slot.iter()}   # start and stop share the slot
    code = _read("Pages", "SpeechPage.xaml.cs")
    assert "QueueText.SpeechStart(" in code and "StopButton.Visibility = _running" in code
    # a row shows state as a badge (text + glyph + colour), never as a bare word
    assert "controls:StatusBadge" in xaml[xaml.index('x:Key="QueueTemplate"'):xaml.index('x:Key="PreflightTemplate"')]
    assert "UnsavedBar" not in xaml, "the speech parameters have no save bar: as in Qt a change is written after a moment"


def test_speech_parameters_are_written_as_they_change_and_a_refused_value_is_marked_at_its_field():
    xaml = _read("Pages", "SpeechPage.xaml")
    root = ET.fromstring(xaml)
    assert [element.attrib[_X_NAME] for element in root.iter() if element.tag.endswith("UnsavedBar")] == []
    for old in ("SaveParamsButton", "SaveAdvancedButton", "SaveAutomationButton", "PaneSaveBar", "OnSaveParamsClick", "OnRevertParamsClick"):
        assert old not in xaml and old not in _read("Pages", "SpeechPage.xaml.cs") and old not in _read("Pages", "SpeechPage.Params.cs"), old
    params = _read("Pages", "SpeechPage.Params.cs")
    # a change is written about 0.6 s after the last edit, without a busy state, and the page registers its flush for closing
    assert "ScheduleParamSave();" in params and "ParamSaveDelayMs = 600" in params and "AutoSaveParamsAsync" in params
    assert "PendingSaves.Register(FlushParamsAsync)" in _read("Pages", "SpeechPage.xaml.cs")
    auto = params[params.index("private async Task<bool> AutoSaveParamsAsync"):params.index("/// <summary>Writes the pending change now")]
    assert "RunAsync(" not in auto, "an automatic write must not switch the page to its busy state (it would disable the box being typed in)"
    save = params[params.index("private async Task<bool> SaveParamsAsync"):]
    save = save[:save.index("private void KeepEditsAfterWrite")]
    assert "ex.Field is { } field" in save and "ShowParamError(field, ex.Message, auto)" in save and "return false;" in save
    shown = params[params.index("private void ShowParamError"):]
    assert "focus: false" in shown[:shown.index("if (field == \"output_dir\")")], "an automatic write never takes the focus from the box being typed in"
    start = _read("Pages", "SpeechPage.xaml.cs")
    start = start[start.index("private async void OnStartClick"):]
    assert "if (!await SaveParamsAsync(false)) return;" in start[:start.index("OnRetryTimingClick")]     # a refused value stops the start
    # the running state disables ONE container, so no nested control can be missed (the old code only reached direct children)
    assert "ParamBody.IsEnabled =" in _read("Pages", "SpeechPage.xaml.cs")
    assert "private static void SetEnabled(Panel" not in _read("Pages", "SpeechPage.xaml.cs")


def test_param_form_follows_the_host_table_and_keeps_text_unfaded():
    form = _without_comments(_FRONTEND / "Infrastructure" / "ParamForm.cs")
    assert "Opacity" not in form and "FontSize" not in form                     # no faded or resized helper text
    for key in ("depends_on", "max_ref", "zero_label"):
        assert f'"{key}"' in form, key
    assert "ParamQtText.Find(key)" in form, "the labels, tool tips and explanations are the Qt words"
    assert "new CheckBox" in form and "new ToggleSwitch" not in form            # check boxes for booleans, like the Qt speech forms
    assert "ParamRules.Holds(" in form and "ParamRules.EffectiveMax(" in form and "ParamRules.ZeroNote(" in form
    assert "public bool ShowError(string key, string message, bool focus = true)" in form and "StartBringIntoView" in form
    assert "Edited" in form and "Revert()" in form and "public FrameworkElement? CreateMirror(string key)" in form
    rules = _without_comments(_FRONTEND / "Infrastructure" / "ParamRules.cs")
    assert "Microsoft.UI" not in rules and "System.Text.Json" not in rules       # pure logic: no UI and no JSON type


def test_speech_rows_never_use_text_selection_and_the_page_shows_preflight_as_rows():
    xaml = _read("Pages", "SpeechPage.xaml")
    template = xaml[xaml.index('x:Key="QueueTemplate"'):xaml.index('x:Key="PreflightTemplate"')]
    assert "IsTextSelectionEnabled" not in template                              # a selectable text would swallow the click that selects the row
    assert 'ListView x:Name="PreflightList"' in xaml and "OpenComponents" in template
    items = _read("ViewModels", "DomainItems.cs")
    assert "App.MainWindow?.NavigateTo(\"components\")" in items and "class PreflightRowItem" in items


def test_speech_page_keeps_a_stable_list_while_a_watched_folder_adds_files():
    code = _read("Pages", "SpeechPage.xaml.cs")
    sync = code[code.index("private void Sync("):]
    sync = sync[:sync.index("private void ApplySnapshot")]
    assert ".Clear()" not in sync and "items.Move(" in sync and "items.Insert(" in sync and "items.RemoveAt(" in sync
    assert "Tabs.SelectedIndex = 0;   // dropped on another sub-page" in code     # a drop shows where the files went
    log = _read("Pages", "SpeechPage.Log.cs")
    assert "LogBuffer.NewLines(_lastTail, tail)" in log and "speech.clear_log" in log


def test_online_page_has_two_work_views_and_a_pinned_parameter_entry():
    xaml = _read("Pages", "OnlinePage.xaml")
    root = ET.fromstring(xaml)
    assert [item.attrib["Text"] for item in root.iter(f"{_XAML_NS}SelectorBarItem")] == ["解析详情", "下载队列"]
    templates = {id(node) for template in root.iter(f"{_XAML_NS}DataTemplate") for node in template.iter()}
    accent = [button.attrib.get(_X_NAME) for button in root.iter(f"{_XAML_NS}Button")
              if "VrfAccentButtonStyle" in button.attrib.get("Style", "") and id(button) not in templates]
    assert accent == ["ParseButton"]                                              # "加入下载队列" is the only one, in the bar that stays in sight
    bar = next(element for element in root.iter() if element.tag.endswith("WorkspaceStatusBar"))
    assert bar.attrib[_X_NAME] == "ParseBar"
    assert "AfterBox" not in xaml and "加入下载队列" in xaml                       # no "下载后" choice: the dialog has Qt's actions
    layout = _read("Pages", "OnlinePage.Layout.cs")
    assert "GetSettingsContent()" in layout
    assert 'primary: "下载并加入队列", secondary: "下载并立即转录", close: "取消"' in layout   # Qt's buttons, transcribe styled as the accent
    assert "下载视频 + 在线字幕（跳过转录）" in xaml and "OnSubtitleDownloadClick" in xaml
    labels = [node.attrib["Text"] for node in root.iter(f"{_XAML_NS}TextBlock") if node.attrib.get("Text", "").endswith(":")]
    assert labels == ["标题:", "来源:", "时长:", "视频流:", "音频流:", "下载模式:", "下载封面:", "在线字幕:", "输出容器:", "预计大小:", "输出目录:", "文件名:"]
    options = [element.attrib[_X_NAME] for element in root.iter() if element.tag.endswith("UnsavedBar")]
    assert options == ["OptionsBar"]
    assert "SaveAuthButton" not in xaml and "SaveOptionsButton" not in xaml        # one save bar, no second save point
    code = _read("Pages", "OnlinePage.xaml.cs")
    assert "KeyChords.FocusLink" in code and "KeyChords.Find" in code and "VirtualKey.Control" in code and "OnUrlKeyDown" in code
    assert "result_id = item.Id, use_cookies = false" in code                          # parse a failed link again without cookies


def test_online_commands_name_their_tasks_in_one_request_and_fall_back_for_an_older_host():
    code = _read("Pages", "OnlinePage.Queue.cs")
    batch = code[code.index("private async Task<(JsonElement Last"):]
    batch = batch[:batch.index("private void ReportRefused")]
    assert '["task_ids"] = chunk' in batch and "Chunk(BatchSize)" in batch and "private const int BatchSize = 200;" in code
    assert 'ex.Code is "task_not_found" or "invalid_argument"' in batch and '["task_id"] = id' in batch     # an older host: one request per task
    options = _read("Pages", "OnlinePage.Options.cs")
    save = options[options.index("private async void OnSaveOptionsClick"):]
    save = save[:save.index("private void OnRevertOptionsClick")]
    assert save.index('"online.set_auth"') < save.index('"online.set_options"')       # the Cookie source first, then the options, from one button
    assert "ex.Field is { } field" in save and "ShowOptionError(field, ex.Message)" in save
    # the Qt dialog has no default-output-folder and no online-subtitle-timing control: neither is collected, so the host keeps the saved values
    assert 'changes["output_dir"]' not in options and "DefaultOutputBox" not in options and "SubtitleTimingBox" not in options
    assert "ImportCookieButton" not in options and "online.import_cookie_file" not in options
    assert "PoTokenBox.Password.Length > 0" in options                                  # the token only when something was typed


def test_the_cover_comes_from_the_hosts_memory_proxy_and_never_from_the_network():
    code = _without_comments(_FRONTEND / "Pages" / "OnlinePage.xaml.cs")
    assert "online.thumbnail" in code and "InMemoryRandomAccessStream" in code and "128 * 1024" in code
    assert "UriSource" not in code and "HttpClient" not in code and "http://" not in code and "https://" not in code
    xaml = _read("Pages", "OnlinePage.xaml")
    assert 'Width="168" Height="96"' in xaml                                          # a fixed slot: the page does not jump when the cover arrives


def test_w7_protocol_fields_are_documented_and_sampled():
    protocol = Path(__file__).resolve().parents[2] / "resources" / "frontend_protocol"
    readme = (protocol / "README.md").read_text(encoding="utf-8")
    for needed in ("progress_overall", "`depends_on`", "`zero_label`", "field:<key>", "`task_ids`", "`recovery_actions`", "`parse_progress`",
                   "`whisper_languages`", "`error_code`", "`stage_label`"):
        assert needed in readme, needed
    samples = (protocol / "valid-messages.jsonl").read_text(encoding="utf-8")
    for needed in ('"task_ids"', '"field:threads"', '"progress_overall"', '"parse_progress"', '"stage_label"', '"recovery_actions"'):
        assert needed in samples, needed
    client = (_CONTRACTS / "BridgeClient.cs").read_text(encoding="utf-8-sig")
    assert 'error.TryGetProperty("actions"' in client and "new BridgeProtocolException(code, explanation, actions)" in client
    exception = (_CONTRACTS / "BridgeProtocol.cs").read_text(encoding="utf-8-sig")
    assert 'const string prefix = "field:";' in exception


def test_w9_submission_protocol_fields_are_documented_and_sampled():
    protocol = Path(__file__).resolve().parents[2] / "resources" / "frontend_protocol"
    readme = (protocol / "README.md").read_text(encoding="utf-8")
    for needed in ("Submission page parity (W9", "`submission.task_to_entry`", "`facts`", "`labels.proceed`", "`parent_tid`",
                   "`parent_name`", "`child_name`", "`archive_url`", "`speed_bps`", "`eta_seconds`", "`state`", "`error`"):
        assert needed in readme, needed
    samples = (protocol / "valid-messages.jsonl").read_text(encoding="utf-8")
    for needed in ('"submission.task_to_entry"', '"facts"', '"labels":{"proceed"', '"uploaded_bytes"', '"speed_bps"', '"eta_seconds"'):
        assert needed in samples, needed
    client = (_CONTRACTS / "BridgeClient.cs").read_text(encoding="utf-8-sig")
    assert '"submission.task_to_entry"' in client[client.index("ClientCapabilities"):client.index("public BridgeClient(")]


# ---- W8: the settings and components pages (docs/winui-ui-parity-plan-20261030.md section 5, appendix D sections 3 and 4) ------

def test_notices_sit_in_a_strip_above_the_page_so_an_error_never_covers_a_button():
    window = ET.fromstring(_read("MainWindow.xaml"))
    nav = next(window.iter(f"{_XAML_NS}NavigationView"))
    holder = next(grid for grid in nav.iter(f"{_XAML_NS}Grid")
                  if any(child.tag.endswith("NoticeHost") for child in grid) and any(child.tag.endswith("Frame") for child in grid))
    rows = [row.attrib["Height"] for row in holder.find(f"{_XAML_NS}Grid.RowDefinitions")]
    assert rows == ["Auto", "*"]
    host = next(child for child in holder if child.tag.endswith("NoticeHost"))
    frame = next(child for child in holder if child.tag.endswith("Frame"))
    assert host.attrib.get("Grid.Row") in (None, "0") and frame.attrib["Grid.Row"] == "1"
    assert "Margin" not in host.attrib, "the strip takes no room while there is no notice"
    control = _read("Controls", "NoticeHost.xaml")
    assert 'VerticalAlignment="Top"' in control and 'HorizontalAlignment="Stretch"' in control and "ScrollViewer" in control
    assert 'VerticalAlignment="Bottom"' not in control
    code = _without_comments(_FRONTEND / "Controls" / "NoticeHost.xaml.cs")
    assert "Margin = active.Count == 0 ? new Thickness(0)" in code


def test_settings_page_is_a_two_level_navigation_and_a_content_header_without_a_save_bar():
    page = _without_comments(_FRONTEND / "Pages" / "ProductSettingsPage.xaml.cs")
    assert "SettingsNavigation _nav = new()" in page
    assert "UnsavedBar" not in page and "_bar." not in page, "settings are written as they change (Qt): there is no save bar"
    for category in ("翻译", "语音转字幕", "在线视频与投稿", "应用"):
        assert f'("{category}", new[]' in page, category
    for route in ('("api", "模型与接口")', '("translate", "翻译请求")', '("terms", "术语与专名")', '("postprocess", "排版与检查")', '("output", "导出")',
                  '("components", "工具与组件")', '("appearance", "外观")', '("appearance-material", "背景与材质")'):
        assert route in page, route
    assert 'KeyboardMap.Bind(this, "settings", "save"' not in page
    # the speech routes have the "保存设置" button in the content header, like Qt
    assert 'Content = "保存设置"' in page and "key.StartsWith(\"speech-\")" in page and "SaveSpeechNowAsync" in page
    assert "KeyChords.NextRoute" in page and "KeyChords.PreviousRoute" in page
    assert "LayoutMath.SettingsNavCompact(" in page and "_routeBox" in page and '"设置类别"' in page
    assert 'PageKit.Header("设置"' in page
    # the fields tell what still has to be written; a failed write keeps every edit (see ProductSettingsPage.AutoSave.cs)
    assert "UnsavedCount()" in page
    auto = _without_comments(_FRONTEND / "Pages" / "ProductSettingsPage.AutoSave.cs")
    assert "ChoiceDelayMs = 150" in auto and "TypedDelayMs = 800" in auto and "OnSecretCommitted" in auto
    assert "UpdateWithRevisionAsync(\"settings.update\"" in auto and "UpdateWithRevisionAsync(\"api.update\"" in auto
    assert "SetEnabled(false)" not in auto, "the controls stay usable while a write runs"
    assert "没有保存" not in auto and "AutoWrite.After(" in auto
    assert "PendingSaves.Register(FlushAsync)" in page
    # a route is built the first time it is opened and keeps its own frame, so coming back never re-parents its content
    assert "_built.TryGetValue(key, out var frame)" in page and "_scroll.ChangeView(0, 0," in page
    # the navigation of the shell changes settings too: the page follows it instead of keeping an old revision or theme
    assert "HostSettings.Saved += OnSettingsSavedElsewhere" in page
    follow = page[page.index("private void OnSettingsSavedElsewhere"):]
    follow = follow[:follow.index("private static string ThemeName")]
    assert "_settingsRevision = revision" in follow and "field.Rebase(settings)" in follow and "field.Load(settings)" in follow
    host_settings = _without_comments(_FRONTEND / "Infrastructure" / "HostSettings.cs")
    assert "public static event Action<JsonElement, long>? Saved;" in host_settings and 'Saved?.Invoke(view, saved.Int("revision"))' in host_settings


def test_settings_navigation_control_follows_the_model_and_the_motion_preference():
    xaml = _read("Controls", "SettingsNavigation.xaml")
    code = _without_comments(_FRONTEND / "Controls" / "SettingsNavigation.xaml.cs")
    assert "VrfSubtleButtonStyle" in xaml and "VrfPaneRowSelectedBrush" in xaml and "PreviewKeyDown" in xaml
    assert "private readonly SettingsNavModel _model = new();" in code
    for call in ("_model.HandleKey(", "_model.Click(", "_model.SelectRoute(", "_model.MoveRoute(", "_model.ScrollTarget(", "_model.Extent("):
        assert call in code, call
    assert "e.Handled = true;" in code, "the focused button must not also click on Enter / Space"
    assert "PrototypeSettings.ReduceMotion" in code and "RegisterDecoration(" in code and "AnimatedVisibility.SetShown(" in code
    assert "SlideMs = 200" in code
    assert "VrfNavHeaderFontSize" in code and "VrfNavRowFontSize" in code and "VrfNavRowIndent" in code
    assert "button.IsTabStop = ReferenceEquals(row, focusRow)" in code, "one tab stop: Tab leaves the list for the content"
    model = _without_comments(_FRONTEND / "Infrastructure" / "SettingsNavModel.cs")
    assert "HeaderHeight = 38" in model and "RowHeight = 32" in model
    metrics = _read("Themes", "Metrics.xaml")
    for key, value in (("VrfNavHeaderHeight", "38"), ("VrfNavRowHeight", "32"), ("VrfNavHeaderFontSize", "14"), ("VrfNavRowFontSize", "13"),
                       ("VrfNavRowIndent", "14"), ("VrfSettingsNavWidth", "216")):
        assert re.search(rf'x:Key="{key}">{value}<', metrics), key


def test_settings_fields_use_sliders_swatches_one_model_box_and_the_providers_kind():
    fields = _without_comments(_FRONTEND / "Pages" / "ProductSettingsPage.Parity.cs")
    # the layer opacities are a preset box plus a number box (Qt's cards); the popup colour is one of the two numbers of the popup card
    for key in ("window_background_opacity", "window_surface_opacity", "window_control_opacity"):
        assert re.search(rf'new OpacityField\("{key}"', fields), key
    assert re.search(r'new IntField\("window_popup_opacity"', fields)
    assert 'new AccentField("accent_color"' in fields
    rich = _without_comments(_FRONTEND / "Infrastructure" / "SettingFieldsRich.cs")
    assert "ColorPicker _picker = new()" in rich and "VrfSwatchStyle" in rich and "IsEditable = true" in rich
    assert "class ModelPickerField" in rich and "class CustomModelsField" in rich
    api = _without_comments(_FRONTEND / "Pages" / "ProductSettingsPage.Api.cs")
    assert 'new ModelPickerField("model"' in api and 'new ModelPickerField("backup_model"' in api
    assert "ProviderRules.Visibility(" in api and "ProviderRules.KindOf(" in api and 'provider.Str("kind")' in api
    assert "EnsureApiSavedAsync()" in api and "_saveTimer?.Stop();" in api, "a pending API edit is written before the check (the key never travels with a check)"
    assert '_checkButton.Content = "立即检查"' in api and "保存并检查连接" not in api
    rules = _without_comments(_FRONTEND / "Infrastructure" / "ProviderRules.cs")
    assert "OpenAI-Compatible" in rules and "Codex (local)" in rules
    # no second dropdown of fetched models and no separate custom list card any more
    assert "已获取的模型" not in api and "自定义模型列表" not in _without_comments(_FRONTEND / "Pages" / "ProductSettingsPage.Fields.cs")


def test_settings_embed_domain_pages_and_own_translation_output_fields():
    fields = _without_comments(_FRONTEND / "Pages" / "ProductSettingsPage.Fields.cs")
    page = _without_comments(_FRONTEND / "Pages" / "ProductSettingsPage.xaml.cs")
    for key in ("batch_output_dir", "batch_auto_export", "batch_pack_export", "translation_resume_enabled"):
        assert key in fields
    for domain in ("TermsPage", "ComponentsPage", "OnlinePage", "SpeechPage", "SubmissionPage"):
        assert f"SharedPage<{domain}>()" in page
    assert "ReleaseEmbeddedPage()" in page and "GetSettingsContent(" in page
    for name in ("ProductSettingsPage.xaml.cs", "ProductSettingsPage.Fields.cs", "ProductSettingsPage.Api.cs", "ProductSettingsPage.Parity.cs"):
        text = _without_comments(_FRONTEND / "Pages" / name)
        assert "Pivot" not in text and "StackPanel { Orientation = Orientation.Horizontal" not in text, name


def test_components_page_is_compact_rows_with_one_main_button_selectors_and_lazy_groups():
    page = _without_comments(_FRONTEND / "Pages" / "ComponentsPage.xaml.cs")
    actions = _without_comments(_FRONTEND / "Pages" / "ComponentsPage.Actions.cs")
    assert "new ComponentRow()" in page and "SetExpanded(section, true, animate: false)" in page
    assert "if (expanded && !section.Built) BuildBody(section);" in page
    assert 'group.Bool("selector")' in page and 'group.Str("unavailable")' in page
    # a selector group checks only the entry it shows, and switching never touches the aggregate "check all"
    select = page[page.index("private void Select(GroupSection section, string id)"):]
    select = select[:select.index("private async Task ResolveOpenGroupsAsync")]
    assert "ResolveIdsAsync(new[] { id })" in select and "check_all" not in select and "ApplyUpdates" not in select
    assert "components.resolve" in page and "ids.Where(i => _resolveRequested.Add(i))" in page
    # cancel is an interrupt; the fallback source still needs a fresh one-time decision per operation
    assert "RunImmediate(" in actions and "components.cancel" in actions
    assert 'RequestWithDecisionsAsync(XamlRoot, "components.approve_fallback"' in actions
    row = _read("Controls", "ComponentRow.xaml")
    root = ET.fromstring(row)
    names = {element.attrib.get(_X_NAME) for element in root.iter() if _X_NAME in element.attrib}
    # Qt's card: the version box, the progress bar, 导入 / 打开组件目录 / 查看组件详情 and the one main button - no "..." menu
    assert {"VersionBox", "Progress", "ImportButton", "FolderButton", "DetailsButton", "PrimaryButton", "Banner", "RetryOfficialButton", "FallbackButton",
            "CancelConsentButton", "Badge"} <= names
    assert "MoreButton" not in names and "Menu" not in names and "MenuFlyout" not in row
    order = [element.attrib.get(_X_NAME) for element in root.iter() if element.attrib.get(_X_NAME) in ("VersionBox", "Progress", "ImportButton", "FolderButton", "DetailsButton", "PrimaryButton")]
    assert order == ["VersionBox", "Progress", "ImportButton", "FolderButton", "DetailsButton", "PrimaryButton"]
    banner = next(element for element in root.iter() if element.attrib.get(_X_NAME) == "Banner")
    buttons = [element for element in banner.iter() if element.tag.endswith("}Button")]
    assert [button.attrib["Content"] for button in buttons] == ["重试官方来源", "使用兜底来源…", "取消"]
    assert any(element.tag.endswith("WrapPanel") for element in banner.iter()), "the three choices sit side by side and wrap when the row is narrow"
    assert "ScrollViewer" not in row, "no horizontally scrolling button strip any more"
    assert "LineIcon.Create(ComponentRows.IconFor(" in _without_comments(_FRONTEND / "Controls" / "ComponentRow.xaml.cs")
    # daily checks never read payload hashes: nothing in the page or the row logic names a hash computation
    for path in (_FRONTEND / "Pages" / "ComponentsPage.xaml.cs", _FRONTEND / "Controls" / "ComponentRow.xaml.cs", _FRONTEND / "Infrastructure" / "ComponentRows.cs"):
        text = _without_comments(path)
        assert "SHA256" not in text and "ComputeHash" not in text and "File.Read" not in text, path.name


def test_w8_protocol_fields_are_documented_and_sampled():
    protocol = Path(__file__).resolve().parents[2] / "resources" / "frontend_protocol"
    readme = (protocol / "README.md").read_text(encoding="utf-8")
    for needed in ("W8, D-H8, D-H9", "`kind`", "`severity`", "`last_checked_at`", "`selector`", "`unavailable`"):
        assert needed in readme, needed
    samples = (protocol / "valid-messages.jsonl").read_text(encoding="utf-8")
    for needed in ('"severity":"info"', '"last_checked_at"', '"selector":true', '"unavailable":"', '"kind":"codex"', '"kind":"compatible"'):
        assert needed in samples, needed


def test_settings_contain_only_what_the_qt_settings_page_has():
    """2026-11-01: the controls the Qt settings page does not have were removed from the WinUI settings (their saved values and the host commands stay)."""
    submission = _without_comments(_FRONTEND / "Pages" / "SubmissionPage.xaml.cs")
    for gone in ("更多选项", "扫码登录", "退出登录", "投稿默认值", "QrStartAsync", "LogoutAsync", "SaveDefaultsAsync", "自动请求标题翻译建议", "ApplyQr"):
        assert gone not in submission, gone
    options = submission[submission.index("private async Task SaveRecommendationOptionsAsync"):]
    options = options[:options.index("private void InsertVariable")]
    # 2026-11-02: title, category and tags each have their own automatic switch (auto_title has no Qt card, the user asked for it)
    assert all(f'["{name}"]' in options for name in ("auto_title", "auto_category", "auto_tags", "compact_prompt"))
    # the online dialog is the Qt dialog: no default output folder, no "在线字幕" timing box (it is a speech setting in Qt), no cookie-file import button
    online = _without_comments(_FRONTEND / "Pages" / "OnlinePage.xaml")
    for gone in ("DefaultOutputBox", "SubtitleTimingBox", "ImportCookieButton"):
        assert gone not in online, gone
    # the speech settings have ONE timing box for the selected engine plus the online-subtitle box, like Qt
    speech = _without_comments(_FRONTEND / "Pages" / "SpeechPage.Settings.cs")
    assert '"转录字幕时间"' in speech and '"在线字幕"' in speech and "_alignTimingBox" in speech and "_onlineTimingBox" in speech
    assert "Whisper 转录后用 Qwen 重新生成时间轴" not in speech and "Qwen ASR 使用对齐器生成时间轴" not in speech
    params = _without_comments(_FRONTEND / "Pages" / "SpeechPage.Params.cs")
    assert '"online_subtitle_timing"' in params
    # terms: without a rule (or a proper noun) the matching "enable" box cannot be used; the default preset cannot be renamed or deleted (Qt)
    terms = _without_comments(_FRONTEND / "Pages" / "TermsPage.xaml.cs")
    assert "SetRuleCounts(" in terms and 'state.Bool("is_default")' in terms
    # the explanation of the thinking strength follows the provider
    api = _without_comments(_FRONTEND / "Pages" / "ProductSettingsPage.Api.cs")
    assert "默认 low；启用后按所选强度调用" in api and "仅部分模型支持；高强度可能增加耗时或用量。" in api
    # components: every entry is a card of its own, the version box and the progress bar are on the card
    row = _read("Controls", "ComponentRow.xaml")
    assert 'x:Name="VersionBox"' in row and 'x:Name="Progress"' in row and "VersionFlyout" not in row and "MenuVersions" not in row
    components = _without_comments(_FRONTEND / "Pages" / "ComponentsPage.xaml.cs")
    assert "CardOf(row)" in components and "Divider()" not in components


def test_settings_are_written_as_they_change_and_have_no_save_buttons():
    """2026-11-01 (user: interaction follows Qt): no save bar, no extra save buttons; the pages register their writes so closing flushes them."""
    for name in ("ProductSettingsPage.xaml.cs", "ProductSettingsPage.AutoSave.cs", "TermsPage.xaml.cs", "SubmissionPage.xaml.cs", "SpeechPage.Params.cs", "SpeechPage.Settings.cs"):
        text = _without_comments(_FRONTEND / "Pages" / name)
        for gone in ("保存提示词设置", "保存模板与标签组", "PaneSaveBar", "RevertClick", "_revert", "UnsavedBar"):
            assert gone not in text, (name, gone)
    terms = _without_comments(_FRONTEND / "Pages" / "TermsPage.xaml.cs")
    assert "public bool HasUnsavedDraft => _tables.Any(table => table.Dirty);" in terms and "PendingSaves.Register(FlushAsync)" in terms
    assert "AutoWrite.After(" in terms and "HostSettings.UpdateAsync(changes)" in terms
    submission = _without_comments(_FRONTEND / "Pages" / "SubmissionPage.xaml.cs")
    assert "PendingSaves.Register(FlushTemplatesAsync)" in submission and '"submission.set_templates"' in submission and "OptionsDirty" in submission
    default_group = submission[submission.index("private void OnGroupDefaultEdited()"):submission.index("private void CreateGroup()")]
    assert "ScheduleTemplateSave();" in default_group, "changing only the default tag group must trigger an automatic write"
    for code, flush in ((terms, "FlushAsync"), (submission, "FlushTemplatesAsync")):
        unloaded = code[code.index("Unloaded +="):]
        unloaded = unloaded[:unloaded.index("};")]
        assert f"_ = {flush}();" in unloaded, "leaving the page must retry a refused write without waiting for another edit"
    window = _without_comments(_FRONTEND / "MainWindow.xaml.cs")
    assert "PendingSaves.FlushAllAsync(" in window and window.index("PendingSaves.FlushAllAsync(") < window.index('"app.request_close"')
    pending = _without_comments(_FRONTEND / "Infrastructure" / "PendingSaves.cs")
    assert "Task.WhenAny(running, Task.Delay(timeout))" in pending, "a stuck host must not keep the window open"
    # a typed key is written when its box is left; the key itself is never shown, and the clear button stays
    fields = _without_comments(_FRONTEND / "Infrastructure" / "SettingFields.cs")
    secret = fields[fields.index("internal sealed class SecretField"):fields.index("internal static class SettingLayout")]
    assert "LostFocus" in secret and "VirtualKey.Enter" in secret and "清除已保存的密钥" in secret
    assert "_box.Password = " in secret and "Password.ToString" not in secret and "ExpectedSecret" not in secret
    assert "密钥以明文保存在本机" in _without_comments(_FRONTEND / "Pages" / "ProductSettingsPage.Api.cs")


def test_the_remaining_qt_parity_items_of_the_settings_pages():
    speech = _without_comments(_FRONTEND / "Pages" / "SpeechPage.Settings.cs")
    # 1. the mirror group of the Qwen alignment route (the same values as the Qwen ASR route, Qt's seven rows and explanations)
    assert '"长音视频定位 · Qwen ASR"' in speech and "BuildMirrorRows()" in speech
    for label in ("定位模型", "定位模型目录", "定位上下文", "推理批大小", "最大生成 token", "目标片段秒数", "最大片段秒数"):
        assert f'"{label}"' in speech, label
    for key in ("qwen_model_directory", "qwen_max_batch", "qwen_max_tokens", "qwen_target_seconds", "qwen_max_seconds"):
        assert f'CreateMirror("{key}")' in speech, key
    form = _without_comments(_FRONTEND / "Infrastructure" / "ParamForm.cs")
    assert "_mirrorSync" in form and "SyncMirrors(entry)" in form and "primary.Value = box.Value" in form
    # 2. the fold button of the form cards: Qt's words, title optional, folded state kept in the session only
    layout = _without_comments(_FRONTEND / "Infrastructure" / "SettingFields.cs")
    assert '"收起"' in layout and '"展开"' in layout and "bool collapsible = false, bool expanded = true" in layout
    assert "settings" not in layout[layout.index("public static StackPanel FormSection"):layout.index("public static void HideFirstRule")].lower().replace("settingsrow", "")
    assert speech.count("collapsible: true") == 4 and 'CollapsedGroups = new() { "Qwen 分段与高级参数" }' in speech
    # 3. the duplicate check and its threshold share one line (and so do the timestamp repair values)
    assert "private readonly StackPanel _duplicateHost = new() { Orientation = Orientation.Horizontal" in speech
    assert '["duplicate_warning_threshold"] = ("重复阈值:", "条")' in speech and '["repair_min_duration_ms"] = ("最小时长:", "ms")' in speech
    # 4. the engine route's status line
    assert 'DefaultComponentStatus = "模型与运行时会在启动前校验"' in speech and "footer.Children.Add(_componentStatus)" in speech
    params = _without_comments(_FRONTEND / "Pages" / "SpeechPage.Params.cs")
    assert "模型与运行时已通过校验并锁定到本次任务" in params and "正在后台检查模型与运行时…" in params
    # 5. the component card: import (with its icon), folder and details icon buttons, no menu; the OpenCode card has Qt's four buttons in Qt's order
    rows = _without_comments(_FRONTEND / "Infrastructure" / "ComponentRows.cs")
    assert "MenuCheck" not in rows and "MenuLinks" not in rows and "先检查组件以取得可信的文件摘要和大小" in rows
    actions = _without_comments(_FRONTEND / "Pages" / "ComponentsPage.Actions.cs")
    assert "foreach (var button in new[] { _install, _import, _folder, _check })" in actions and "MenuFlyout" not in actions
    assert "ShowLinksAsync" not in actions and "ComponentAction.Links" not in _without_comments(_FRONTEND / "Controls" / "ComponentRow.xaml.cs")
    # 6. the preset delete button is a plain one
    assert 'Btn("删除"' in _without_comments(_FRONTEND / "Pages" / "TermsPage.xaml.cs")
    # 7. the speech routes have Qt's "保存设置" in the content header
    product = _without_comments(_FRONTEND / "Pages" / "ProductSettingsPage.xaml.cs")
    assert 'Content = "保存设置"' in product
    # 8. the advanced rows are Qt's two columns with Qt's words
    qt = _without_comments(_FRONTEND / "Infrastructure" / "ParamQtText.cs")
    for text in ("最短语音段", "片段重叠（秒）", "Karaoke 字体", "顶层规则", "单位秒；上限 30，截断时只细分失败片段", "0 用默认 512；截断后细分失败片段"):
        assert text in qt, text


def test_page_wide_shortcuts_do_not_show_accelerator_tooltips_or_eat_edit_keys():
    root = Path(__file__).resolve().parents[2] / "frontend/winui/VideoRepublishForge.Frontend"
    code = (root / "Infrastructure" / "KeyboardMap.cs").read_text(encoding="utf-8-sig")
    # a chord bound on a page would otherwise pop a "Ctrl+S" tool tip over every control inside it
    assert "KeyboardAcceleratorPlacementMode = KeyboardAcceleratorPlacementMode.Hidden" in code
    # plain chords (Delete, Enter, F2 ...) never fire while a text box has the focus
    assert "plain && IsTextInputFocused" in code
    # no product chord may take a standard text-editing shortcut
    chords = (root / "Infrastructure" / "KeyChord.cs").read_text(encoding="utf-8-sig")
    for key in "ACVXYZ":
        assert f'new("{key}", Ctrl: true)' not in chords, f"Ctrl+{key} belongs to the text boxes"


def test_number_boxes_use_inline_spin_buttons_not_the_floating_compact_popup():
    root = Path(__file__).resolve().parents[2] / "frontend/winui/VideoRepublishForge.Frontend"
    for path in list(root.rglob("*.cs")) + list(root.rglob("*.xaml")):
        text = path.read_text(encoding="utf-8-sig")
        assert 'SpinButtonPlacementMode="Compact"' not in text, path.name
        assert "NumberBoxSpinButtonPlacementMode.Compact" not in text, path.name
