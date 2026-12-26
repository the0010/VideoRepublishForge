using System.Collections.ObjectModel;
using System.ComponentModel;
using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Navigation;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using Windows.ApplicationModel.DataTransfer;
using Windows.Storage;
using Windows.System;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Real translation workspace. The Python host owns documents, rows, revisions, runs and exports;
/// this page renders them, sends commands, and keeps editor text the host has not yet confirmed.
/// One surface: the file pane (draggable; a drawer in a narrow window), the open file with its adaptive command area and subtitle table
/// (edited inside the row), the log and the status bar with the scope, the task actions and the one primary action; "检查字幕与人名" is a
/// modal dialog layer over the page. This file holds the lifecycle, the file list, import and the translation task;
/// the rows are in TranslationWorkspacePage.Rows.cs and the remaining file/record/export commands in TranslationWorkspacePage.Parity.cs.
/// </summary>
public sealed partial class TranslationWorkspacePage : Page
{
    private const int PageRows = 200;
    private static readonly TimeSpan LongCommand = TimeSpan.FromSeconds(60);

    private readonly ObservableCollection<WorkspaceDocument> _documents = new();
    private readonly ObservableCollection<WorkspaceDocument> _shown = new();
    private readonly VersionedDrafts<(string Document, string Row)> _drafts = new();
    private readonly HashSet<(string Document, string Row)> _pendingEdits = new();
    private readonly DispatcherTimer _reloadTimer = new() { Interval = TimeSpan.FromMilliseconds(250) };
    private WorkspaceDocument? _current;
    private string _filter = "all";
    private string _exportDir = string.Empty;
    private bool _busy;
    private bool _loadedOnce;
    private bool _suppressSelection;
    private bool _updatingChecks;
    private bool _narrow;
    private bool _drawerOpen;
    private double _filePaneWidth = 260;
    private string? _taskId;
    private string? _runId;
    private bool _taskActive;
    private bool _canCancel;
    private bool _stopping;
    private string _taskState = string.Empty;
    private string _taskText = string.Empty;
    private IReadOnlyList<string> _lastLog = Array.Empty<string>();
    private PrimaryAction _primary = new("开始翻译（当前文件）", false, "start", TranslateScope.Current, string.Empty);

    public bool HasUnsubmittedDrafts => _drafts.Count > 0;

    public TranslationWorkspacePage()
    {
        InitializeComponent();
        // The log drawer and the status bar are part of the workspace surface, not cards of their own: only a hairline above each.
        foreach (var bar in new FrameworkElement[] { StatusBar, Log })
        {
            if ((bar as UserControl)?.Content is not Border barSurface) continue;
            barSurface.Style = null;
            barSurface.Background = null;
            barSurface.CornerRadius = new CornerRadius(0);
            barSurface.BorderThickness = new Thickness(0, 1, 0, 0);
            barSurface.BorderBrush = ThemeBrush("VrfLineBrush");
        }
        NavigationCacheMode = NavigationCacheMode.Required;
        DocumentList.ItemsSource = _shown;
        InitializeRows();
        BuildFilterMenu();
        _reloadTimer.Tick += async (_, _) =>
        {
            _reloadTimer.Stop();
            await ReloadRowsQuietlyAsync();
        };
        Loaded += OnLoaded;
        Root.ActualThemeChanged += (_, _) => ApplyLayoutMode(Root.ActualWidth);
        Unloaded += (_, _) =>
        {
            Appearance.Changed -= ApplyPreviewPreferences;
            if (App.Bridge is null) return;
            App.Bridge.Disconnected -= OnDisconnected;
            App.Bridge.EventReceived -= OnHostEvent;
        };
        InitializeParity();
        BindKeys();
        UpdateAvailability();
    }

    /// <summary>
    /// Shortcuts of this page (KeyChords). Page level: Ctrl+O imports, Ctrl+F searches the files, Ctrl+L the log, Ctrl+G jumps to a row, F6 moves
    /// between the file list, the table and the primary action. In the table: Ctrl+M merge, Ctrl+T retranslate, Delete, F2 / Enter edit the translation.
    /// Each acts only when the button of the same command is available.
    /// </summary>
    private void BindKeys()
    {
        KeyboardMap.Bind(this, "translation", "add-srt", KeyChords.Open, () => { if (ImportButton.IsEnabled) OnAddClick(ImportButton, new RoutedEventArgs()); });
        KeyboardMap.Bind(this, "translation", "find-file", KeyChords.Find, FocusFileSearch);
        KeyboardMap.Bind(this, "translation", "log", KeyChords.Log, () => { if (Log.Visibility == Visibility.Visible) Log.IsExpanded = !Log.IsExpanded; });
        KeyboardMap.Bind(this, "translation", "goto-row", KeyChords.GoToRow, () => { if (JumpButton.IsEnabled) ShowJumpFlyout(); });
        KeyboardMap.Bind(this, "translation", "next-region", KeyChords.NextRegion, CycleFocus);
        KeyboardMap.Bind(RowList, "translation", "merge-rows", KeyChords.MergeRows, () => { if (MergeRowsButton.IsEnabled) OnMergeRowsClick(MergeRowsButton, new RoutedEventArgs()); });
        KeyboardMap.Bind(RowList, "translation", "retranslate-rows", KeyChords.Retranslate, () => { if (RowsButton.IsEnabled) OnRetranslateRowsClick(RowsButton, new RoutedEventArgs()); });
        KeyboardMap.Bind(RowList, "translation", "delete-rows", KeyChords.Delete, () => { if (DeleteRowsButton.IsEnabled) OnDeleteRowsClick(DeleteRowsButton, new RoutedEventArgs()); });
        KeyboardMap.Bind(RowList, "translation", "edit-row", KeyChords.EditRow, FocusEditor);
        KeyboardMap.Bind(RowList, "translation", "open-row", KeyChords.OpenRow, FocusEditor);
        ToolTipService.SetToolTip(ImportButton, KeyboardMap.Hint("导入字幕", KeyChords.Open));
        ToolTipService.SetToolTip(Log, KeyboardMap.Hint("翻译日志", KeyChords.Log));
    }

    private void FocusFileSearch()
    {
        if (_documents.Count == 0) return;
        if (_narrow) SetDrawer(true);
        FileSearch.Focus(FocusState.Keyboard);
        FileSearch.SelectAll();
    }

    /// <summary>F6: file list, then table, then the primary action, then around again.</summary>
    private void CycleFocus()
    {
        var targets = new List<Control> { DocumentList, RowList, (Control)(_taskActive ? StopButton : StartMain) };
        if (_narrow && !_drawerOpen) targets.Remove(DocumentList);
        var focused = FocusManager.GetFocusedElement(XamlRoot) as DependencyObject;
        var index = targets.FindIndex(target => IsInside(target, focused));
        var next = targets[(index + 1) % targets.Count];
        if (ReferenceEquals(next, RowList) && RowList.Items.Count > 0 && RowList.SelectedItem is null) RowList.SelectedIndex = 0;
        next.Focus(FocusState.Keyboard);
    }

    private static bool IsInside(DependencyObject container, DependencyObject? element)
    {
        for (var node = element; node is not null; node = VisualTreeHelper.GetParent(node))
            if (ReferenceEquals(node, container)) return true;
        return false;
    }

    // ---- lifecycle -------------------------------------------------------------------------
    private async void OnLoaded(object sender, RoutedEventArgs args)
    {
        if (App.Bridge is null || App.BridgeBootstrap is null)
        {
            ShowNotice("没有连接到后台服务。请通过 main.py --frontend winui 启动本界面。", InfoBarSeverity.Error);
            return;
        }
        App.Bridge.Disconnected -= OnDisconnected;
        App.Bridge.Disconnected += OnDisconnected;
        App.Bridge.EventReceived -= OnHostEvent;
        App.Bridge.EventReceived += OnHostEvent;
        Appearance.Changed -= ApplyPreviewPreferences;
        Appearance.Changed += ApplyPreviewPreferences;
        await LoadParitySettingsAsync();
        await RunAsync(async () =>
        {
            var boot = await App.BridgeBootstrap;
            if (!_loadedOnce)
            {
                _loadedOnce = true;
                ApplyDocuments(boot.Items("documents"), boot.Str("active_document_id"));
                foreach (var note in boot.Strings("restore_notes")) ShowNotice(note, InfoBarSeverity.Warning);
                var task = boot.Obj("domains").Obj("translation").Obj("task");
                if (task.ValueKind == JsonValueKind.Object) ApplyTask(task);
                await LoadRowsAsync();
            }
            else
            {
                var list = await App.Bridge.RequestAsync("documents.list", new { });
                ApplyDocuments(list.Items("documents"), list.Str("active_document_id"));
                if (_taskId is not null) ApplyTask(await App.Bridge.RequestAsync("tasks.get", HostUi.Args(("task_id", _taskId), ("run_id", _runId))));
                await RefreshWindowAsync();
            }
        });
    }

    private void OnDisconnected(string reason) => DispatcherQueue.TryEnqueue(() =>
    {
        ShowNotice(reason, InfoBarSeverity.Error);
        UpdateAvailability();
    });

    // ---- layout: wide = pane beside the table, narrow = pane as a drawer over it ------------------
    private void OnPaneDragDelta(object? sender, double delta)
    {
        if (_narrow) return;
        _filePaneWidth = Math.Clamp(_filePaneWidth + delta, 220, 360);
        ApplyLayoutMode(Root.ActualWidth);
    }

    private void OnPageSizeChanged(object sender, SizeChangedEventArgs e)
    {
        // The check dialog: 960 x 640 at most (Qt's size), never larger than the page.
        CheckDialog.Width = Math.Max(320, Math.Min(960, Root.ActualWidth - 32));
        CheckDialog.Height = Math.Max(320, Math.Min(640, Root.ActualHeight - 32));
        var margin = (Thickness)Application.Current.Resources["VrfPageMargin"];
        var width = e.NewSize.Width - margin.Left - margin.Right;
        var narrow = width < (double)Application.Current.Resources["VrfCompactContentWidth"];
        if (narrow != _narrow) { _narrow = narrow; _drawerOpen = false; }
        ApplyLayoutMode(width);
    }

    private void ApplyLayoutMode(double workWidth)
    {
        var paneWidth = _filePaneWidth;
        FilesToggle.Visibility = _narrow && _documents.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
        FilesToggle.IsChecked = _drawerOpen;
        if (_narrow)
        {
            // A drawer over the table: it covers the left of the surface, a transparent scrim behind it closes it, Esc closes it.
            Grid.SetColumnSpan(FilePane, 3);
            FilePane.HorizontalAlignment = HorizontalAlignment.Left;
            FilePane.Width = Math.Max(200, Math.Min(paneWidth, workWidth - 48));
            // A drawer covers the table, so it needs an opaque base under the (possibly translucent) surface fill: the app background first.
            FilePane.Background = ThemeBrush("VrfAppBackgroundBrush");
            PaneGrid.Background = ThemeBrush("VrfSurfaceBrush");
            FilePane.BorderBrush = ThemeBrush("VrfLineBrush");
            FilePane.BorderThickness = new Thickness(0, 0, 1, 0);
            FilePane.CornerRadius = new CornerRadius(12, 0, 0, 12);
            Canvas.SetZIndex(FilePane, 3);
            Canvas.SetZIndex(PaneScrim, 2);
            FilePane.Visibility = _drawerOpen ? Visibility.Visible : Visibility.Collapsed;
            PaneScrim.Visibility = _drawerOpen ? Visibility.Visible : Visibility.Collapsed;
            PaneColumn.Width = new GridLength(0);
            PaneDivider.Visibility = Visibility.Collapsed;
        }
        else
        {
            Grid.SetColumnSpan(FilePane, 1);
            FilePane.HorizontalAlignment = HorizontalAlignment.Stretch;
            FilePane.ClearValue(WidthProperty);
            FilePane.Background = null;
            PaneGrid.Background = null;
            FilePane.BorderThickness = new Thickness(0);
            FilePane.CornerRadius = new CornerRadius(0);
            FilePane.Visibility = Visibility.Visible;
            PaneScrim.Visibility = Visibility.Collapsed;
            PaneColumn.Width = new GridLength(paneWidth);
            PaneDivider.Visibility = Visibility.Visible;
        }
    }

    /// <summary>
    /// The command area of the open file, like Qt's command bar: wide = file | selection | view on one row; when the file keeps less than its
    /// minimum width next to the other two groups, the file takes its own row and selection (left) and view (right) go under it. The groups
    /// are measured by their content, so the choice does not flip when the selection text changes.
    /// </summary>
    private void OnCommandBarSizeChanged(object sender, SizeChangedEventArgs e) => ArrangeCommandBar(e.NewSize.Width);

    private bool? _commandWide;

    private void ArrangeCommandBar(double width)
    {
        if (width <= 0) return;
        var infinite = new Windows.Foundation.Size(double.PositiveInfinity, double.PositiveInfinity);
        SelectionGroup.Measure(infinite);
        ViewGroup.Measure(infinite);
        var spacing = CommandBar.ColumnSpacing;
        var wide = ObjectHeader.MinWidth + spacing * 2 + SelectionGroup.DesiredSize.Width + ViewGroup.DesiredSize.Width <= width;
        if (wide == _commandWide) return;
        _commandWide = wide;
        CommandBar.RowSpacing = wide ? 0 : 6;
        Grid.SetRow(ObjectHeader, 0); Grid.SetColumn(ObjectHeader, 0); Grid.SetColumnSpan(ObjectHeader, wide ? 1 : 3);
        Grid.SetRow(SelectionGroup, wide ? 0 : 1); Grid.SetColumn(SelectionGroup, wide ? 1 : 0); Grid.SetColumnSpan(SelectionGroup, 1);
        SelectionGroup.HorizontalAlignment = wide ? HorizontalAlignment.Right : HorizontalAlignment.Left;
        Grid.SetRow(ViewGroup, wide ? 0 : 1); Grid.SetColumn(ViewGroup, 2); Grid.SetColumnSpan(ViewGroup, 1);
        ViewGroup.HorizontalAlignment = HorizontalAlignment.Right;
    }

    /// <summary>
    /// A brush of the theme the page is showing now. Application.Current.Resources[key] does not know the element theme and would return the
    /// brush of another theme (a dark drawer on a light page), so the registry's brush of the page's ActualTheme is used.
    /// </summary>
    private Brush ThemeBrush(string key) =>
        TokenRegistry.Get(key, Root.ActualTheme == ElementTheme.Dark ? "Dark" : "Light") ?? (Brush)Application.Current.Resources[key];

    private void SetDrawer(bool open)
    {
        if (!_narrow) return;
        _drawerOpen = open;
        ApplyLayoutMode(Root.ActualWidth);
        if (open) DocumentList.Focus(FocusState.Programmatic);
        else if (FilesToggle.Visibility == Visibility.Visible) FilesToggle.Focus(FocusState.Programmatic);
    }

    /// <summary>Toggled by a click, a key or an assistive technology; ApplyLayoutMode sets the same state back without a change, so there is no loop.</summary>
    private void OnFilesToggleChanged(object sender, RoutedEventArgs e)
    {
        if (_narrow && (FilesToggle.IsChecked == true) != _drawerOpen) SetDrawer(FilesToggle.IsChecked == true);
    }
    private void OnScrimTapped(object sender, TappedRoutedEventArgs e) => SetDrawer(false);

    private void OnPageKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key != VirtualKey.Escape) return;
        // The check dialog is modal: it is closed first, and a running check is stopped with its own button, not by a stray Esc.
        if (IsCheckOpen) { if (!Check.IsRunning) CloseCheckPanel(); e.Handled = true; }
        else if (_narrow && _drawerOpen) { SetDrawer(false); e.Handled = true; }
    }

    // ---- file list: ticking is not opening ---------------------------------------------------------
    /// <summary>Ticking a file only changes what batch actions use; it never opens the file.</summary>
    private void OnDocumentPropertyChanged(object? sender, PropertyChangedEventArgs e)
    {
        if (_updatingChecks || e.PropertyName != nameof(WorkspaceDocument.IsChecked)) return;
        UpdateBatchBar();
        UpdateAvailability();
    }

    /// <summary>Space ticks or unticks the focused file; Enter opens it; opening a file stays with the list's own selection.</summary>
    private void OnDocumentKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key == VirtualKey.Space && DocumentList.SelectedItem is WorkspaceDocument document)
        {
            document.IsChecked = !document.IsChecked;
            e.Handled = true;
        }
        else if (e.Key == VirtualKey.Enter && _narrow) { SetDrawer(false); e.Handled = true; }
    }

    private void OnDocumentContextRequested(UIElement sender, ContextRequestedEventArgs e)
    {
        // The row that was hit becomes the open file, so the menu's file commands (path, folder) act on what was clicked.
        for (var node = e.OriginalSource as DependencyObject; node is not null; node = VisualTreeHelper.GetParent(node))
        {
            if (node is not ListViewItem { Content: WorkspaceDocument document }) continue;
            DocumentList.SelectedItem = document;
            DocMenuTick.Text = document.IsChecked ? "取消勾选" : "勾选";
            break;
        }
    }

    private void OnDocMenuTickClick(object sender, RoutedEventArgs e)
    {
        if (DocumentList.SelectedItem is WorkspaceDocument document) document.IsChecked = !document.IsChecked;
    }

    private async void OnDocMenuRemoveClick(object sender, RoutedEventArgs e)
    {
        if (DocumentList.SelectedItem is WorkspaceDocument document && !document.Running) await RemoveAsync(new[] { document }, discard: false);
    }

    private void OnSelectAllClick(object sender, RoutedEventArgs e)
    {
        _updatingChecks = true;
        try { DocumentSelection.ToggleAll(_shown, item => item.IsChecked, (item, value) => item.IsChecked = value); }
        finally { _updatingChecks = false; }
        UpdateBatchBar();
        UpdateAvailability();
    }

    /// <summary>The batch bar appears only while files are ticked; it says how many and acts on them.</summary>
    private void UpdateBatchBar()
    {
        var ticked = CheckedDocuments().Count;
        BatchText.Text = ticked == 0 ? string.Empty : $"已选 {ticked} 项";
        var all = _shown.Count > 0 && ticked == _shown.Count;
        SelectAllButton.Content = all ? "取消全选" : "全选";
        SelectAllButton.IsEnabled = _shown.Count > 0;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(SelectAllButton, all ? "取消全选当前列表的字幕文件" : "全选当前列表的字幕文件");
        AnimatedVisibility.SetShown(BatchBar, ticked > 0);
    }

    // ---- host events (reader thread) --------------------------------------------------------
    private void OnHostEvent(JsonElement message)
    {
        var name = message.GetProperty("event").GetString();
        if (name is not ("documents.rows_changed" or "documents.changed" or "tasks.progress" or "tasks.changed" or "tasks.log" or "subtitles.check_changed")) return;
        var payload = message.GetProperty("payload").Clone();
        DispatcherQueue.TryEnqueue(() =>
        {
            switch (name)
            {
                case "documents.rows_changed":
                    ApplySummary(payload.Obj("summary"));
                    if (_current is not null && payload.Str("document_id") == _current.Id && !_reloadTimer.IsEnabled) _reloadTimer.Start();
                    break;
                case "tasks.log":
                    AppendLog(payload.Strings("lines"), replace: false);
                    break;
                case "documents.changed":
                    foreach (var summary in payload.Items("documents")) ApplySummary(summary);
                    RefreshShown();
                    ShowDocumentInfo();
                    break;
                case "subtitles.check_changed":
                    ApplyCheckState(payload);
                    break;
                default:
                    ApplyTask(payload);
                    break;
            }
        });
    }

    // ---- documents ---------------------------------------------------------------------------
    private void ApplyDocuments(IReadOnlyList<JsonElement> summaries, string activeId)
    {
        var ids = summaries.Select(item => item.Str("document_id")).ToHashSet();
        foreach (var gone in _documents.Where(item => !ids.Contains(item.Id)).ToList())
        {
            gone.PropertyChanged -= OnDocumentPropertyChanged;
            _documents.Remove(gone);
        }
        foreach (var summary in summaries)
        {
            var existing = _documents.FirstOrDefault(item => item.Id == summary.Str("document_id"));
            if (existing is null)
            {
                var added = WorkspaceDocument.From(summary);
                added.PropertyChanged += OnDocumentPropertyChanged;
                _documents.Add(added);
            }
            else existing.Update(summary);
        }
        ApplyDisplayNames();
        _suppressSelection = true;
        var target = _documents.FirstOrDefault(item => item.Id == activeId) ?? _current ?? _documents.LastOrDefault();
        if (target != _current)
        {
            _current = target;
            ResetRowsView();
        }
        RefreshShown();
        // The list selection is only "the open file". It is NOT mixed with the ticked files: batch actions use the check boxes.
        DocumentList.SelectedItem = _current is not null && _shown.Contains(_current) ? _current : null;
        _suppressSelection = false;
        ApplyWorkArea();
        ShowDocumentInfo();
        UpdateAvailability();
    }

    /// <summary>Files with the same name in different folders get the shortest folder text that tells them apart.</summary>
    private void ApplyDisplayNames()
    {
        var titles = DocumentLabels.Titles(_documents.Select(item => (item.Id, item.Path, item.Title)));
        foreach (var document in _documents) document.Display = titles.GetValueOrDefault(document.Id, document.Title);
    }

    /// <summary>Nothing open: the whole area is the drop target. Otherwise the workspace surface.</summary>
    private void ApplyWorkArea()
    {
        var any = _documents.Count > 0;
        EmptyPage.Visibility = any ? Visibility.Collapsed : Visibility.Visible;
        Surface.Visibility = any ? Visibility.Visible : Visibility.Collapsed;
        if (!any) { _drawerOpen = false; CloseCheckPanel(); }
        ApplyLayoutMode(Root.ActualWidth);
    }

    private void ApplySummary(JsonElement summary)
    {
        if (summary.ValueKind != JsonValueKind.Object) return;
        _documents.FirstOrDefault(item => item.Id == summary.Str("document_id"))?.Update(summary);
        ShowDocumentInfo();
        UpdateAvailability();
    }

    private async void OnDocumentSelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppressSelection) return;
        // A filter that hides the open file clears the list selection; the table keeps showing the open file.
        if (DocumentList.SelectedItem is not WorkspaceDocument selected || selected == _current) return;
        _current = selected;
        ResetRowsView();
        ShowDocumentInfo();
        if (_narrow) SetDrawer(false);
        if (IsCheckOpen) CloseCheckPanel();
        try
        {
            if (_current is not null && App.Bridge?.IsConnected == true)
                await App.Bridge.RequestAsync("documents.activate", new { document_id = _current.Id });
            await LoadRowsAsync();
        }
        catch (Exception ex) { ShowNotice($"切换文件失败：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
        UpdateAvailability();
    }

    // ---- import / drag and drop ---------------------------------------------------------------------
    private async void OnAddClick(object sender, RoutedEventArgs e)
    {
        IReadOnlyList<string> paths;
        try { paths = await HostUi.PickSrtFilesAsync(); }
        catch (Exception ex) { ShowNotice($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
        if (paths.Count > 0) await ImportAsync(paths);
    }

    private void OnImportSplitClick(SplitButton sender, SplitButtonClickEventArgs args) => OnAddClick(sender, new RoutedEventArgs());

    private void OnDragEnter(object sender, DragEventArgs e) => SetDropHighlight(e.DataView.Contains(StandardDataFormats.StorageItems));
    private void OnDragLeave(object sender, DragEventArgs e) => SetDropHighlight(false);

    private void OnDragOver(object sender, DragEventArgs e)
    {
        if (!e.DataView.Contains(StandardDataFormats.StorageItems)) return;
        e.AcceptedOperation = DataPackageOperation.Copy;
        e.DragUIOverride.Caption = "添加 SRT 字幕或文件夹";
        SetDropHighlight(true);
    }

    private void SetDropHighlight(bool on)
    {
        EmptyPage.IsDropHighlighted = on;
        Surface.BorderBrush = ThemeBrush(on ? "VrfAccentBrush" : "VrfLineBrush");
    }

    private async void OnDrop(object sender, DragEventArgs e)
    {
        SetDropHighlight(false);
        var deferral = e.GetDeferral();
        try
        {
            var items = await e.DataView.GetStorageItemsAsync();
            var files = items.Where(item => item is StorageFile && item.Path.EndsWith(".srt", StringComparison.OrdinalIgnoreCase)).Select(item => item.Path).ToList();
            var folders = items.Where(item => item is StorageFolder).Select(item => item.Path).ToList();
            if (files.Count == 0 && folders.Count == 0) { ShowNotice("只能添加 .srt 字幕文件或装有字幕的文件夹。", InfoBarSeverity.Warning); return; }
            if (files.Count > 0) await ImportAsync(files);
            foreach (var folder in folders) await ImportFolderAsync(folder);
        }
        catch (Exception ex) { ShowNotice($"无法读取拖入的文件：{ex.Message}", InfoBarSeverity.Error); }
        finally { deferral.Complete(); }
    }

    private async Task ImportAsync(IReadOnlyList<string> paths)
    {
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("documents.import_files", new { paths }, mutation: true, timeout: LongCommand);
            ApplyDocuments(result.Items("documents"), result.Str("active_document_id"));
            var skipped = result.Items("skipped");
            var imported = result.Items("imported").Count;
            if (skipped.Count > 0)
            {
                var detail = string.Join("；", skipped.Take(3).Select(item => $"{System.IO.Path.GetFileName(item.Str("path"))}：{item.Str("message")}"));
                ShowNotice($"已添加 {imported} 个文件，{skipped.Count} 个未添加。{detail}", imported == 0 ? InfoBarSeverity.Warning : InfoBarSeverity.Informational);
            }
            else ShowNotice($"已添加 {imported} 个字幕文件。", InfoBarSeverity.Success);
            await LoadRowsAsync();
        });
    }

    private async void OnRemoveClick(object sender, RoutedEventArgs e) => await RemoveAsync(CheckedDocuments(), discard: false);

    // ---- translation ---------------------------------------------------------------------------------
    private async void OnRetranslateCurrentClick(object sender, RoutedEventArgs e) => await StartAsync("current", "retranslate");
    private async void OnRetranslateAllClick(object sender, RoutedEventArgs e) => await StartAsync("all", "retranslate");

    private async void OnRetranslateRowsClick(object sender, RoutedEventArgs e)
    {
        var rows = RowList.SelectedItems.OfType<WorkspaceRow>().Select(row => row.RowId).ToList();
        if (rows.Count == 0 || _current is null) return;
        await StartAsync("rows", "continue", rows);
    }

    private async Task StartAsync(string scope, string mode, IReadOnlyList<string>? rowIds = null)
    {
        if (!CommitDraftsFirst()) return;
        await RunAsync(async () =>
        {
            var documentId = _current?.Id;
            var result = await HostUi.RequestWithDecisionsAsync(XamlRoot, "translation.start", decision => HostUi.Args(
                ("scope", scope), ("mode", mode), ("document_id", documentId), ("row_ids", rowIds), ("decision_id", decision)));
            if (result is null) { ShowNotice("已取消，未做任何改动。", InfoBarSeverity.Informational); return; }
            ApplyTask(result.Value.Obj("task"));
            HideNotice();
        });
    }

    /// <summary>The primary action of the status bar: translate, or (when the scope is fully translated) export, for the chosen scope.</summary>
    private async void OnPrimaryClick(object sender, RoutedEventArgs args)
    {
        var action = _primary;
        if (!action.Enabled) return;
        if (action.Kind == "export")
        {
            switch (action.Scope)
            {
                case TranslateScope.Checked: OnExportSelectedClick(sender, new RoutedEventArgs()); break;
                default: await ExportAsync("translated", false); break;
            }
            return;
        }
        switch (action.Scope)
        {
            case TranslateScope.Checked: await StartCheckedAsync(); break;
            default: await StartAsync("current", "continue"); break;
        }
    }

    /// <summary>
    /// "Stop comes before everything else": the click does not wait behind the page's busy gate (a save, add or export in flight would
    /// swallow it). The task state shown afterwards is the host's (ApplyTask), so nothing claims "stopped" before the host does.
    /// </summary>
    private async void OnStopClick(object sender, RoutedEventArgs e)
    {
        if (_taskId is null || _stopping) return;
        await PageKit.RunImmediate(
            async () => ApplyTask(await App.Bridge!.RequestAsync("tasks.cancel", HostUi.Args(("task_id", _taskId), ("run_id", _runId)), mutation: true)),
            message => ShowNotice(message, InfoBarSeverity.Error), "停止未完成");
    }

    private void ApplyTask(JsonElement task)
    {
        if (task.ValueKind != JsonValueKind.Object || !task.TryGet("task_id", out _)) return;
        var incomingTask = task.Str("task_id");
        if (_taskId is not null && incomingTask != _taskId && _taskActive) return; // stale stream
        var wasActive = _taskActive;
        if (_taskId != incomingTask) { _lastLog = Array.Empty<string>(); Log.Clear(); }
        _taskId = incomingTask;
        _runId = task.Str("run_id");
        var state = task.Str("state");
        _taskState = state;
        _taskActive = !task.Bool("terminal");
        _canCancel = task.Bool("can_cancel");
        _stopping = state == "cancelling";
        var total = (int)task.Int("total");
        var completed = (int)task.Int("completed");
        StatusBar.ProgressVisible = _taskActive;
        StatusBar.IsIndeterminate = _taskActive && (total == 0 || state is "pending" or "cancelling");
        StatusBar.ProgressValue = total > 0 ? Math.Min(100, completed * 100.0 / total) : 0;
        StatusBar.IsPaused = _stopping;
        StatusBar.IsError = state == "failed";
        var label = state switch
        {
            "pending" => "排队中", "running" => "翻译中", "cancelling" => "正在停止…", "cancelled" => "已停止",
            "completed" => "已完成", "failed" => "失败", _ => state,
        };
        var files = task.Items("files");
        var running = files.FirstOrDefault(file => file.Str("status") == "running");
        var where = running.ValueKind == JsonValueKind.Object ? $"，正在处理 {running.Str("title")}" : string.Empty;
        _taskText = $"{label}：{completed:N0} / {total:N0} 行{(files.Count > 1 ? $"，共 {files.Count} 个文件" : string.Empty)}{where}";
        // The file rows show the state of their file inside this task (waiting / running / paused / failed ...); files the task does not mention show none.
        foreach (var document in _documents)
            document.TaskStatus = files.FirstOrDefault(file => file.Str("document_id") == document.Id) is { ValueKind: JsonValueKind.Object } file ? file.Str("status") : null;
        AppendLog(task.Strings("log"), replace: true);
        var errors = task.Items("errors");
        if (errors.Count > 0)
        {
            var first = errors[0];
            var severe = errors.Any(item => item.Str("code") is "file_failed" or "worker_failed");
            var title = first.Str("title");
            ShowNotice($"{(title.Length > 0 ? title + "：" : string.Empty)}{first.Str("message")}{(errors.Count > 1 ? $"（另有 {errors.Count - 1} 条，见翻译日志）" : string.Empty)}",
                severe ? InfoBarSeverity.Error : InfoBarSeverity.Warning);
        }
        else if (!_taskActive && state == "completed") ShowNotice("翻译完成。可以检查译文后导出。", InfoBarSeverity.Success);
        else if (!_taskActive && state == "cancelled") ShowNotice("翻译已停止，已完成的译文已保留，可再次“继续翻译”。", InfoBarSeverity.Informational);
        ApplyTaskExtras(task);
        UpdateAvailability();
        if (wasActive && !_taskActive) _ = AfterTaskEndedAsync();
    }

    private async Task AfterTaskEndedAsync()
    {
        try
        {
            var list = await App.Bridge!.RequestAsync("documents.list", new { });
            ApplyDocuments(list.Items("documents"), list.Str("active_document_id"));
            await RefreshWindowAsync();
        }
        catch (Exception ex) { ShowNotice($"刷新失败：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
    }

    /// <summary>
    /// The log drawer: every task update carries the tail of the log, so only lines not seen yet are appended (events of "tasks.log" carry
    /// new lines only).
    /// </summary>
    private void AppendLog(IReadOnlyList<string> lines, bool replace)
    {
        if (lines.Count == 0) return;
        var fresh = replace ? LogBuffer.NewLines(_lastLog, lines) : lines;
        if (replace) _lastLog = lines;
        foreach (var line in fresh) Log.Append(line);
        Log.Visibility = Log.Buffer.Count == 0 ? Visibility.Collapsed : Visibility.Visible;
    }

    // ---- shared plumbing -----------------------------------------------------------------------------------
    private async Task RunAsync(Func<Task> operation)
    {
        if (_busy) return;
        _busy = true;
        UpdateAvailability();
        try { await operation(); }
        catch (Exception ex) { ShowNotice($"操作未完成：{HostUi.Describe(ex)} 编辑框中的输入已保留。", InfoBarSeverity.Error); }
        finally { _busy = false; UpdateAvailability(); }
    }

    /// <summary>The latest result in the shell's notice stack: it does not move the page, and only the newest one of this page is kept.</summary>
    private void ShowNotice(string message, InfoBarSeverity severity) => PageKit.Notify("translation.status", message, severity);

    private void HideNotice() => App.MainWindow?.Notifier.Dismiss("translation.status");

    private void UpdateAvailability()
    {
        var connected = App.Bridge?.IsConnected == true;
        var free = connected && !_busy;
        var hasDocument = _current is not null;
        var selectedRows = RowList.SelectedItems.Count;
        var ticked = CheckedDocuments().Count;
        ImportButton.IsEnabled = free;
        ImportFilesItem.IsEnabled = ImportFolderItem.IsEnabled = free;
        EmptyPage.IsEnabled = free;
        RetranslateCurrentButton.IsEnabled = free && hasDocument && !_taskActive;
        RetranslateAllButton.IsEnabled = free && _documents.Count > 0 && !_taskActive;
        RowsButton.IsEnabled = free && hasDocument && selectedRows > 0 && !_taskActive;
        UndoButton.IsEnabled = free && _current?.CanUndo == true && !_taskActive;
        RedoButton.IsEnabled = free && _current?.CanRedo == true && !_taskActive;
        ExportButton.IsEnabled = free && hasDocument && !_taskActive;
        FolderButton.IsEnabled = connected;
        OptionsButton.IsEnabled = connected;
        MergeRowsButton.IsEnabled = free && hasDocument && selectedRows >= 2 && !_taskActive;
        DeleteRowsButton.IsEnabled = free && hasDocument && selectedRows >= 1 && !_taskActive;
        CheckButton.IsEnabled = connected && hasDocument && _current?.RowCount > 0 && (IsCheckOpen || free);
        PrioritizeButton.IsEnabled = free && hasDocument && _taskActive && !_stopping;
        AppendButton.IsEnabled = free && ticked > 0 && _taskActive && !_stopping;
        ClearFinishedButton.IsEnabled = free && _documents.Count > 0;
        TaskMenuButton.IsEnabled = connected;
        CopyPathButton.IsEnabled = DocMenuCopyPath.IsEnabled = hasDocument && (_current?.Path.Length ?? 0) > 0;
        OpenFolderButton.IsEnabled = DocMenuOpenFolder.IsEnabled = hasDocument && (_current?.Path.Length ?? 0) > 0;
        DocMenuRemove.IsEnabled = free && hasDocument && _current?.Running != true;
        BatchStartButton.IsEnabled = free && ticked > 0 && !_taskActive;
        // Pausing files is an interrupt: it must not wait for the page's busy gate (see OnPauseClick).
        BatchPauseButton.IsEnabled = connected && ticked > 0 && _taskActive && !_stopping;
        MoreFilesButton.IsEnabled = free;
        BatchExportItem.IsEnabled = free && !_taskActive;
        RemoveButton.IsEnabled = free && ticked > 0 && CheckedDocuments().All(item => !item.Running);
        DeleteRecordsItem.IsEnabled = free && ticked > 0 && CheckedDocuments().All(item => !item.Running);
        KeepSavedButton.IsEnabled = free;
        ReloadSourceButton.IsEnabled = free && _current?.Running != true;
        PreviousButton.IsEnabled = connected && _window.HasPrevious;
        RowFilterItem.IsEnabled = free && hasDocument;
        MoreRowsButton.IsEnabled = connected && hasDocument;
        JumpButton.IsEnabled = hasDocument && _window.Total > 0;
        Editor.IsEnabled = connected && _editing is not null;
        var hasDraft = _editing is not null && _current is not null && _drafts.ContainsKey((_current.Id, _editing.RowId));
        CommitButton.IsEnabled = free && hasDraft;
        RevertButton.IsEnabled = hasDraft;
        UpdateRowSelectionText(selectedRows);
        UpdateStatusBar();
    }

    /// <summary>The words and state of the status bar: the task (or what is open), its progress, and the one primary action.</summary>
    private void UpdateStatusBar()
    {
        var connected = App.Bridge?.IsConnected == true;
        var free = connected && !_busy;
        ScopeFacts Facts(IEnumerable<WorkspaceDocument> documents)
        {
            var list = documents.ToList();
            return new ScopeFacts(list.Count, list.Sum(item => item.TranslatedCount), list.Sum(item => item.UntranslatedCount));
        }
        _primary = PrimaryActions.For(Facts(_current is null ? Array.Empty<WorkspaceDocument>() : new[] { _current }), Facts(CheckedDocuments()));
        StartText.Text = _primary.Text;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(StartMain, _primary.Text);
        ToolTipService.SetToolTip(StartMain, $"自动（勾选的文件，否则当前文件）。{_primary.Tip}");
        StartMain.IsEnabled = free && _primary.Enabled && !_taskActive;
        StartGroup.Visibility = _taskActive ? Visibility.Collapsed : Visibility.Visible;
        StopButton.Visibility = _taskActive ? Visibility.Visible : Visibility.Collapsed;
        StopButton.IsEnabled = connected && _taskActive && _canCancel && !_stopping;
        StopText.Text = _stopping ? "正在停止…" : "停止翻译";
        StatusBar.Summary = _taskId is not null ? _taskText
            : _current is not null ? $"{_current.Display}：{DocumentLabels.Progress(_current.TranslatedCount, _current.RowCount)} 行"
            : "就绪：添加字幕后翻译勾选的文件，未勾选时翻译当前文件。";
        if (!connected) StatusBar.Summary = "没有连接到后台服务，无法翻译。";
        else if (_busy && !_taskActive) StatusBar.Summary = $"正在处理…　{StatusBar.Summary}";
    }

    private static string Truncate(string text, int length) => text.Length <= length ? text : text[..length] + "…";
}
