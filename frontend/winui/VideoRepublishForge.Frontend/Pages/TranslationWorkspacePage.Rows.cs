using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using Windows.ApplicationModel.DataTransfer;
using Windows.System;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// The subtitle rows of the open file (Q7, option A). The table is one growing window onto the host's list (<see cref="IncrementalRows{T}"/>): the
/// first 200 rows load with the file, the next ones load by the host's cursor while the user scrolls, "跳到行" starts a window at that row and
/// "显示前面的行" adds the rows above it. There are no pages and no row is skipped (the host may cut a page short, and the next request starts
/// at the cursor it returned). While a translation runs only the visible part of a large window is re-read; the rest is refreshed when it scrolls
/// into view or when the task ends. Editing, structure edits and the row menu are here too.
/// </summary>
public sealed partial class TranslationWorkspacePage
{
    private readonly ColumnLayout _columns = new(52, 112);
    private IncrementalRows<WorkspaceRow> _window = null!;
    private readonly DispatcherTimer _scrollTimer = new() { Interval = TimeSpan.FromMilliseconds(400) };
    private WorkspaceRow? _editing;
    private bool _updatingEditor;
    private long _loadingFor;
    private int _documentTotal;
    private bool _rowsStale;
    private ScrollViewer? _rowScroll;

    private void InitializeRows()
    {
        _window = new IncrementalRows<WorkspaceRow>(row => row.RowId, (existing, fresh) => existing.CopyFrom(fresh));
        RowList.ItemsSource = _window.Items;
        TableHeader.Layout = _columns;
        _columns.Changed += (_, _) => ApplyColumnsToRealized();
        RowList.ContainerContentChanging += (sender, args) =>
        {
            // A container that goes back to the recycle queue gives the editor back first (the draft stays in _drafts).
            if (args.InRecycleQueue) { OnRowContainerChanging(sender, args); return; }
            ApplyRowLayout(args.ItemContainer);
        };
        RowList.Loaded += (_, _) => AttachScroll();
        _scrollTimer.Tick += async (_, _) =>
        {
            _scrollTimer.Stop();
            if (_rowsStale) await RefreshVisibleAsync();
        };
    }

    private void AttachScroll()
    {
        if (_rowScroll is not null) return;
        _rowScroll = FindScrollViewer(RowList);
        if (_rowScroll is not null) _rowScroll.ViewChanged += OnRowsScrolled;
    }

    private static ScrollViewer? FindScrollViewer(DependencyObject root)
    {
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(root); i++)
        {
            var child = VisualTreeHelper.GetChild(root, i);
            if (child is ScrollViewer viewer) return viewer;
            if (FindScrollViewer(child) is { } nested) return nested;
        }
        return null;
    }

    /// <summary>Near the end of what is loaded, ask the host for the next rows; when rows changed while a task ran, re-read what came into view.</summary>
    private async void OnRowsScrolled(object? sender, ScrollViewerViewChangedEventArgs e)
    {
        if (_rowScroll is null) return;
        if (_window.HasMore && _rowScroll.ScrollableHeight - _rowScroll.VerticalOffset < 800)
        {
            try { await LoadMoreAsync(); }
            catch (Exception ex) { ShowNotice($"读取更多字幕行失败：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
        }
        if (_rowsStale && !e.IsIntermediate) { _scrollTimer.Stop(); _scrollTimer.Start(); }
    }

    // ---- columns and preview preferences -------------------------------------------------------------------
    private void ApplyColumnsToRealized()
    {
        if (RowList.ItemsPanelRoot is not Panel panel) return;
        foreach (var item in panel.Children.OfType<ListViewItem>()) ApplyRowLayout(item);
    }

    /// <summary>Column widths of the shared layout and the density (lines per cell) on one realized row.</summary>
    private void ApplyRowLayout(ContentControl item)
    {
        if (item.ContentTemplateRoot is not Grid grid || grid.ColumnDefinitions.Count < 4) return;
        grid.ColumnDefinitions[0].Width = new GridLength(_columns.IndexPx);
        grid.ColumnDefinitions[1].Width = new GridLength(_columns.TimePx);
        grid.ColumnDefinitions[2].Width = new GridLength(_columns.SourceWeight, GridUnitType.Star);
        grid.ColumnDefinitions[3].Width = new GridLength(_columns.TranslationWeight, GridUnitType.Star);
        var lines = Appearance.PreviewLines;
        foreach (var child in grid.Children)
        {
            if (child is TextBlock { Style: not null } block && Grid.GetColumn(block) == 2) block.MaxLines = lines;
            else if (child is Grid cell && Grid.GetColumn(cell) == 3)
                foreach (var inner in cell.Children.OfType<TextBlock>()) inner.MaxLines = lines;
        }
    }

    private void ApplyPreviewPreferences()
    {
        RowList.FontSize = Appearance.PreviewFontSize;
        ApplyColumnsToRealized();
    }

    // ---- loading: reset, forward, backward, refresh ---------------------------------------------------------
    /// <summary>A different file (or none) is open: the old window and the editor go away at once.</summary>
    private void ResetRowsView()
    {
        _window.Reset(0);
        _rowsStale = false;
        SetEditor(null);
        PositionText.Text = string.Empty;
        PreviousButton.Visibility = Visibility.Collapsed;
        EmptyRows.Visibility = Visibility.Visible;
    }

    private async Task<JsonElement> RequestRowsAsync(WorkspaceDocument document, int offset, int limit, string filter) =>
        (await App.Bridge!.RequestAsync("documents.rows", new { document_id = document.Id, offset, limit, filter })).Clone();

    /// <summary>Starts a fresh window at the top of the open file (a different file, a filter change, an import) and loads its first rows.</summary>
    private async Task LoadRowsAsync(int startOffset = 0)
    {
        if (_current is null || App.Bridge is null)
        {
            ResetRowsView();
            UpdateAvailability();
            return;
        }
        _window.Reset(startOffset);
        _rowsStale = false;
        await LoadMoreAsync();
    }

    /// <summary>The next rows after the window, from the cursor the host returned. Short pages are fine: nothing is skipped.</summary>
    private async Task LoadMoreAsync()
    {
        var document = _current;
        if (document is null || App.Bridge is null || !_window.HasMore && _window.Items.Count > 0) return;
        var generation = _window.Generation;
        if (_loadingFor == generation) return;
        var filter = _filter;
        var offset = _window.Cursor;
        _loadingFor = generation;
        try
        {
            var page = await RequestRowsAsync(document, offset, PageRows, filter);
            if (document != _current || filter != _filter) return;
            var rows = page.Items("rows").Select(WorkspaceRow.From).ToList();
            MarkDrafts(rows);
            if (_window.TryAppend(generation, offset, rows, (int)page.Int("total"), (int)page.Int("next_offset"))) WindowChanged(page);
        }
        finally { if (_loadingFor == generation) _loadingFor = 0; }
    }

    /// <summary>The rows above the window: asks for the rows that end where the window starts (joining short host pages).</summary>
    private async void OnPreviousClick(object sender, RoutedEventArgs e)
    {
        var document = _current;
        if (document is null || !_window.HasPrevious) return;
        var generation = _window.Generation;
        var filter = _filter;
        var (from, limit) = IncrementalRows<WorkspaceRow>.PreviousRequest(_window.Start, PageRows);
        var collected = new List<WorkspaceRow>();
        var offset = from;
        var total = _window.Total;
        try
        {
            while (offset < from + limit)
            {
                var page = await RequestRowsAsync(document, offset, Math.Min(PageRows, from + limit - offset), filter);
                if (document != _current || filter != _filter) return;
                var rows = page.Items("rows").Select(WorkspaceRow.From).ToList();
                if (rows.Count == 0) break;
                collected.AddRange(rows);
                total = (int)page.Int("total");
                offset = (int)page.Int("next_offset");
            }
            MarkDrafts(collected);
            if (collected.Count > 0 && _window.TryPrepend(generation, from, collected, total)) WindowChanged(default);
        }
        catch (Exception ex) { ShowNotice($"读取前面的字幕行失败：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
    }

    /// <summary>
    /// Brings the whole window up to date (after a translation, an undo, a structure edit): the rows from the window start are read again,
    /// up to what was shown, and the selection is restored by row id. If the window start no longer exists, the file is shown from the top.
    /// </summary>
    private async Task RefreshWindowAsync()
    {
        var document = _current;
        if (document is null || App.Bridge is null) { ResetRowsView(); return; }
        if (_window.Items.Count == 0) { await LoadRowsAsync(_window.Start); return; }
        var generation = _window.Generation;
        var filter = _filter;
        var wanted = Math.Min(_window.Items.Count, 10_000);
        var selectedIds = RowList.SelectedItems.OfType<WorkspaceRow>().Select(row => row.RowId).ToHashSet();
        var fresh = new List<WorkspaceRow>();
        var offset = _window.Start;
        var total = 0;
        var next = offset;
        JsonElement last = default;
        try
        {
            while (fresh.Count < wanted)
            {
                var page = await RequestRowsAsync(document, offset, Math.Min(PageRows, wanted - fresh.Count), filter);
                if (document != _current || filter != _filter) return;
                var rows = page.Items("rows").Select(WorkspaceRow.From).ToList();
                total = (int)page.Int("total");
                next = (int)page.Int("next_offset");
                last = page;
                if (rows.Count == 0) break;
                fresh.AddRange(rows);
                offset = next;
                if (offset >= total) break;
            }
        }
        catch (BridgeProtocolException)
        {
            // The window start is past the end now (rows were deleted or merged): start again from the top.
            await LoadRowsAsync();
            return;
        }
        MarkDrafts(fresh);
        _suppressSelection = true;
        var result = _window.Refresh(generation, fresh, total, next);
        if (result == RefreshResult.Rebuilt)
            foreach (var row in _window.Items.Where(item => selectedIds.Contains(item.RowId))) RowList.SelectedItems.Add(row);
        _suppressSelection = false;
        _rowsStale = false;
        if (result != RefreshResult.Stale) WindowChanged(last);
    }

    /// <summary>Quiet reload after the host changed rows (translation results, edits): a small window is read again completely, a large one only where it is visible.</summary>
    private async Task ReloadRowsQuietlyAsync()
    {
        if (_current is null || App.Bridge?.IsConnected != true) return;
        try
        {
            if (_taskActive && _window.Items.Count > 600) await RefreshVisibleAsync();
            else await RefreshWindowAsync();
        }
        catch (Exception ex) { ShowNotice($"刷新字幕行失败：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
    }

    private async Task RefreshVisibleAsync()
    {
        var document = _current;
        if (document is null || App.Bridge is null || _window.Items.Count == 0) return;
        if (RowList.ItemsPanelRoot is not ItemsStackPanel { FirstVisibleIndex: >= 0 } panel) { _rowsStale = true; return; }
        var fromIndex = Math.Max(0, panel.FirstVisibleIndex - 20);
        var toIndex = Math.Min(_window.Items.Count - 1, panel.LastVisibleIndex + 20);
        var generation = _window.Generation;
        var filter = _filter;
        var fresh = new List<WorkspaceRow>();
        var offset = _window.Start + fromIndex;
        var total = _window.Total;
        while (fresh.Count < toIndex - fromIndex + 1)
        {
            var page = await RequestRowsAsync(document, offset, Math.Min(PageRows, toIndex - fromIndex + 1 - fresh.Count), filter);
            if (document != _current || filter != _filter) return;
            var rows = page.Items("rows").Select(WorkspaceRow.From).ToList();
            total = (int)page.Int("total");
            if (rows.Count == 0) break;
            fresh.AddRange(rows);
            offset = (int)page.Int("next_offset");
        }
        MarkDrafts(fresh);
        var result = _window.RefreshRange(generation, fromIndex, fresh, total);
        if (result == RefreshResult.Rebuilt) { await RefreshWindowAsync(); return; }
        // Rows outside the visible stretch may be old: they are read again when they scroll into view or the task ends.
        _rowsStale = _taskActive && _window.Items.Count > toIndex - fromIndex + 1;
        WindowChanged(default);
    }

    private void MarkDrafts(IEnumerable<WorkspaceRow> rows)
    {
        if (_current is null) return;
        foreach (var row in rows) row.HasDraft = _drafts.ContainsKey((_current.Id, row.RowId));
    }

    /// <summary>The window changed: position text, empty state, the button for the rows above, the editor.</summary>
    private void WindowChanged(JsonElement page)
    {
        if (page.ValueKind == JsonValueKind.Object)
        {
            ApplySummary(page.Obj("summary"));
            _documentTotal = (int)page.Int("document_total");
        }
        EmptyRows.Visibility = _window.Items.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        EmptyRows.Text = _window.Items.Count == 0 && _window.Total == 0 && _filter == "untranslated" ? "没有未翻译的行。"
            : _window.Items.Count == 0 ? "该文件没有字幕行。" : "从左侧选择字幕文件，在这里校对译文。";
        PreviousButton.Visibility = _window.HasPrevious ? Visibility.Visible : Visibility.Collapsed;
        if (_window.Items.Count == 0) PositionText.Text = string.Empty;
        else
        {
            var first = _window.Items[0].Number;
            var last = _window.Items[^1].Number;
            var more = _window.HasMore ? "，向下滚动加载更多" : string.Empty;
            PositionText.Text = $"第 {first:N0}–{last:N0} 行，共 {_documentTotal:N0} 行" + (_filter == "all" ? string.Empty : $"（筛选后 {_window.Total:N0} 行）") + more;
        }
        RefreshEditorFromSelection();
        UpdateAvailability();
    }

    private async void OnRowFilterClick(object sender, RoutedEventArgs e)
    {
        var tag = (sender as RadioMenuFlyoutItem)?.Tag as string ?? "all";
        if (tag == _filter) return;
        _filter = tag;
        ShowRowFilter();
        await RunAsync(() => LoadRowsAsync());
    }

    /// <summary>The row filter lives in the "行操作" menu: its radio items and the entry's text say which one is on.</summary>
    private void ShowRowFilter()
    {
        FilterAllRows.IsChecked = _filter == "all";
        FilterUntranslatedRows.IsChecked = _filter == "untranslated";
        RowFilterItem.Text = _filter == "untranslated" ? "行筛选：仅未翻译" : "行筛选";
    }

    // ---- jump to a row ------------------------------------------------------------------------------------------
    private void OnJumpFlyoutOpened(object? sender, object e)
    {
        JumpBox.Maximum = Math.Max(1, _documentTotal);
        JumpBox.Value = RowList.SelectedItem is WorkspaceRow row ? row.Number : double.NaN;
        JumpBox.Focus(FocusState.Programmatic);
    }

    private void OnJumpMenuClick(object sender, RoutedEventArgs e) =>
        DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, ShowJumpFlyout);

    /// <summary>The jump box opens under the "行操作" button (menu entry or Ctrl+G); the menu has closed by then.</summary>
    private void ShowJumpFlyout() => JumpFlyout.ShowAt(MoreRowsButton);

    private async void OnJumpGoClick(object sender, RoutedEventArgs e) => await JumpFromBoxAsync();

    private async Task JumpFromBoxAsync()
    {
        // Enter in the box runs this through the button's accelerator before the box has turned its text into a value: read the text.
        if (!int.TryParse(JumpBox.Text.Trim(), out var number) && double.IsNaN(JumpBox.Value)) return;
        if (number == 0) number = (int)JumpBox.Value;
        JumpFlyout.Hide();
        await JumpToRowAsync(number);
    }

    /// <summary>
    /// Shows row <paramref name="number"/> (1-based position in the file): if it is in the window it is selected and scrolled to, otherwise a new
    /// window starts a little above it. The row filter is switched to "all rows", because a number only means a position in the whole file.
    /// </summary>
    private async Task JumpToRowAsync(int number)
    {
        if (number <= 0 || _current is null) return;
        if (_filter != "all")
        {
            _filter = "all";
            ShowRowFilter();
        }
        await RunAsync(async () =>
        {
            var target = _window.Find(row => row.Number == number);
            if (target is null)
            {
                await LoadRowsAsync(IncrementalRows<WorkspaceRow>.JumpStart(number));
                for (var attempt = 0; attempt < 20 && _window.Find(row => row.Number == number) is null && _window.HasMore; attempt++) await LoadMoreAsync();
                target = _window.Find(row => row.Number == number);
            }
            if (target is null) { ShowNotice($"找不到第 {number} 行（文件共 {_documentTotal:N0} 行）。", InfoBarSeverity.Warning); return; }
            RowList.SelectedItem = target;
            RowList.ScrollIntoView(target, ScrollIntoViewAlignment.Leading);
        });
    }

    // ---- selection, the editor and the row menu ----------------------------------------------------------------------
    private void OnRowSelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppressSelection) return;
        RefreshEditorFromSelection();
        UpdateAvailability();
    }

    private void UpdateRowSelectionText(int selectedRows) =>
        SelectionText.Text = selectedRows == 0 ? "未选择字幕" : $"已选 {selectedRows} 行";

    private void RefreshEditorFromSelection()
    {
        var selected = RowList.SelectedItems.OfType<WorkspaceRow>().ToList();
        var target = selected.Count == 1 ? selected[0] : null;
        // A reload (translation results arriving, a refresh) must not throw the user out of the cell they are typing in: the same row stays
        // in edit mode, with its draft; without a draft the text follows the host.
        if (target is not null && _inlineEditorHost is not null && _editing is not null && target.RowId == _editing.RowId && _current is not null)
        {
            _editing = target;
            if (!_drafts.ContainsKey((_current.Id, target.RowId)))
            {
                var baseline = target.Status == "translated" ? target.Translation : string.Empty;
                _updatingEditor = true;
                if (Editor.Text != baseline) Editor.Text = baseline;
                _updatingEditor = false;
            }
            return;
        }
        SetEditor(target);
    }

    /// <summary>
    /// The selected row (exactly one) is the row the editor is for. The editor control itself is not shown until the user asks to edit
    /// (<see cref="FocusEditor"/>); its text and any unsubmitted draft are kept here either way.
    /// </summary>
    private void SetEditor(WorkspaceRow? row)
    {
        ReturnInlineEditor();
        _editing = row;
        _updatingEditor = true;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(Editor, row is null ? "当前行译文编辑框" : $"第 {row.Number} 行译文编辑框");
        var draft = row is not null && _current is not null && _drafts.TryGetValue((_current.Id, row.RowId), out _);
        var text = row is null ? string.Empty : (draft ? _drafts[(_current!.Id, row.RowId)] : row.Status == "translated" ? row.Translation : string.Empty);
        if (Editor.Text != text) Editor.Text = text;
        _updatingEditor = false;
    }

    /// <summary>
    /// F2, Enter or a double click on a row: the editor moves into the translation cell of the selected row and takes the cursor. There is no
    /// editor area of its own. A row that is not realized yet is scrolled into view first; if its container still does not exist (the list is
    /// being rebuilt), one more try follows when the layout has settled.
    /// </summary>
    private void FocusEditor() => BeginInlineEdit(retry: true);

    private void BeginInlineEdit(bool retry)
    {
        var row = _editing;
        if (row is null) return;
        RowList.ScrollIntoView(row);
        RowList.UpdateLayout();
        if (RowList.ContainerFromItem(row) is not ListViewItem container || FindInlineHost(container) is not { } host)
        {
            if (retry) DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, () => { if (ReferenceEquals(_editing, row)) BeginInlineEdit(retry: false); });
            return;
        }
        if (!ReferenceEquals(_inlineEditorHost, host))
        {
            ReturnInlineEditor();
            DetailPane.Children.Remove(EditorBar);
            host.Content = EditorBar;
            _inlineEditorHost = host;
            if (ReadoutOf(host) is { } readout) readout.Visibility = Visibility.Collapsed;
        }
        EditorBar.Visibility = Visibility.Visible;
        Editor.Focus(FocusState.Keyboard);
        Editor.Select(Editor.Text.Length, 0);
    }

    private ContentControl? _inlineEditorHost;

    private static ContentControl? FindInlineHost(DependencyObject node)
    {
        if (node is ContentControl { Name: "InlineEditorHost" } host) return host;
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(node); i++)
            if (FindInlineHost(VisualTreeHelper.GetChild(node, i)) is { } found) return found;
        return null;
    }

    /// <summary>The read-only text of the translation cell that shares its parent with the editor host (hidden while the editor is in the cell).</summary>
    private static FrameworkElement? ReadoutOf(ContentControl host) =>
        (host.Parent as Grid)?.Children.OfType<Grid>().FirstOrDefault(cell => cell.Name == "TranslationReadout");

    /// <summary>
    /// Takes the editor out of its row and parks it again. Called before the selection changes, after a commit or revert, and - the important
    /// one - before the row's container is recycled, so the control is never lost with the container. The text typed so far is already in the
    /// draft store (every change is recorded), so nothing is lost either way and the row keeps its draft dot.
    /// </summary>
    private void ReturnInlineEditor()
    {
        if (_inlineEditorHost is { } host)
        {
            host.Content = null;
            if (ReadoutOf(host) is { } readout) readout.Visibility = Visibility.Visible;
            _inlineEditorHost = null;
            Grid.SetRow(EditorBar, 5);
            if (!DetailPane.Children.Contains(EditorBar)) DetailPane.Children.Add(EditorBar);
        }
        EditorBar.Visibility = Visibility.Collapsed;
    }

    private void OnRowContainerChanging(ListViewBase sender, ContainerContentChangingEventArgs args)
    {
        if (args.InRecycleQueue && _inlineEditorHost is { } host && FindInlineHost(args.ItemContainer) is { } recycled && ReferenceEquals(recycled, host))
            ReturnInlineEditor();
    }

    private void OnEditRowClick(object sender, RoutedEventArgs e) => FocusEditor();
    private void OnRowDoubleTapped(object sender, DoubleTappedRoutedEventArgs e)
    {
        // A double click inside the open editor selects a word there; it must not start the edit again.
        if (e.OriginalSource is DependencyObject source && IsInside(EditorBar, source)) return;
        FocusEditor();
    }

    /// <summary>Right click: the row under the pointer becomes the selection (unless it already is part of it), then the menu opens.</summary>
    private void OnRowContextRequested(UIElement sender, ContextRequestedEventArgs e)
    {
        for (var node = e.OriginalSource as DependencyObject; node is not null; node = VisualTreeHelper.GetParent(node))
        {
            if (node is not ListViewItem { Content: WorkspaceRow row }) continue;
            if (!RowList.SelectedItems.Contains(row)) RowList.SelectedItem = row;
            return;
        }
    }

    private void OnRowMenuOpening(object? sender, object e)
    {
        var selected = RowList.SelectedItems.Count;
        RowMenuEdit.IsEnabled = selected == 1 && _editing is not null;
        RowMenuRetranslate.IsEnabled = RowsButton.IsEnabled;
        RowMenuMerge.IsEnabled = MergeRowsButton.IsEnabled;
        RowMenuDelete.IsEnabled = DeleteRowsButton.IsEnabled;
        RowMenuCopySource.IsEnabled = RowMenuCopyTranslation.IsEnabled = selected > 0;
    }

    private void OnCopySourceClick(object sender, RoutedEventArgs e) => CopyRows(row => row.Source);
    private void OnCopyTranslationClick(object sender, RoutedEventArgs e) => CopyRows(row => row.Status == "translated" ? row.Translation : string.Empty);

    private void CopyRows(Func<WorkspaceRow, string> text)
    {
        var rows = RowList.SelectedItems.OfType<WorkspaceRow>().OrderBy(row => row.Number).ToList();
        if (rows.Count == 0) return;
        try
        {
            var package = new DataPackage();
            package.SetText(string.Join("\n", rows.Select(text)));
            Clipboard.SetContent(package);
        }
        catch (Exception ex) { ShowNotice($"无法写入剪贴板：{ex.Message}", InfoBarSeverity.Error); }
    }

    // ---- editing the translation -----------------------------------------------------------------------------------
    private void OnEditorTextChanged(object sender, TextChangedEventArgs e)
    {
        if (_updatingEditor || _editing is null || _current is null) return;
        var text = Editor.Text.Replace("\r\n", "\n").Replace('\r', '\n');
        var baseline = _editing.Status == "translated" ? _editing.Translation : string.Empty;
        var key = (_current.Id, _editing.RowId);
        if (text == baseline && !_pendingEdits.Contains(key)) _drafts.Remove(key);
        else _drafts.Set(key, text);
        _editing.HasDraft = _drafts.ContainsKey(key);
        UpdateAvailability();
    }

    private async void OnEditorKeyDown(object sender, KeyRoutedEventArgs e)
    {
        var control = Microsoft.UI.Input.InputKeyboardSource.GetKeyStateForCurrentThread(VirtualKey.Control)
            .HasFlag(Windows.UI.Core.CoreVirtualKeyStates.Down);
        if (e.Key == VirtualKey.Enter && control)
        {
            e.Handled = true;
            await CommitAsync();
        }
        else if (e.Key == VirtualKey.Escape) { e.Handled = true; OnRevertClick(sender, e); RowList.Focus(FocusState.Keyboard); }
    }

    private async void OnCommitClick(object sender, RoutedEventArgs e) => await CommitAsync();

    private void OnRevertClick(object sender, RoutedEventArgs e)
    {
        if (_editing is null || _current is null) return;
        _drafts.Remove((_current.Id, _editing.RowId));
        _editing.HasDraft = false;
        SetEditor(_editing);
        UpdateAvailability();
    }

    private async Task CommitAsync()
    {
        var row = _editing;
        var document = _current;
        if (row is null || document is null || !_drafts.TryGetValue((document.Id, row.RowId), out var value)) return;
        var key = (document.Id, row.RowId);
        var version = _drafts.Version(key);
        await RunAsync(async () =>
        {
            _pendingEdits.Add(key);
            try
            {
                var result = await App.Bridge!.RequestAsync("documents.edit", new
                {
                    document_id = document.Id, row_id = row.RowId, expected_revision = row.Revision,
                    field = "translation", value,
                }, mutation: true);
                _drafts.Acknowledge(key, version);
                row.HasDraft = _drafts.ContainsKey(key);
                row.Update(result.Obj("row"));
                ApplySummary(result.Obj("document"));
                if (_current == document && _editing?.RowId == row.RowId) SetEditor(row);
                ShowNotice("译文已提交（保存在工作区，导出后才写入 SRT 文件）。", InfoBarSeverity.Success);
            }
            catch (BridgeProtocolException ex) when (ex.Code is "revision_conflict")
            {
                // Keep the draft: the row changed at the host (for example a fresh machine result).
                await RefreshWindowAsync();
                ShowNotice($"{ex.Message} 你的输入仍保留在编辑框中，核对最新译文后可再次提交。", InfoBarSeverity.Warning);
            }
            finally { _pendingEdits.Remove(key); }
        });
    }

    private bool CommitDraftsFirst()
    {
        if (_drafts.Count == 0) return true;
        ShowNotice($"有 {_drafts.Count} 行译文尚未提交。请先提交（Ctrl+Enter）或还原后再继续。", InfoBarSeverity.Warning);
        return false;
    }

    private async void OnUndoClick(object sender, RoutedEventArgs e) => await HistoryAsync("documents.undo");
    private async void OnRedoClick(object sender, RoutedEventArgs e) => await HistoryAsync("documents.redo");

    private async Task HistoryAsync(string method)
    {
        if (_current is null || !CommitDraftsFirst()) return;
        var document = _current;
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync(method, new { document_id = document.Id }, mutation: true);
            ApplySummary(result.Obj("document"));
            await RefreshWindowAsync();
            var number = result.Obj("row").Int("number");
            ShowNotice($"{(method.EndsWith("undo") ? "已撤销" : "已重做")}第 {number} 行的译文编辑。", InfoBarSeverity.Informational);
        });
    }

    // ---- structure edits (T02/T03) -----------------------------------------------------------------------------------
    private async void OnMergeRowsClick(object sender, RoutedEventArgs e) => await StructureAsync(merge: true);
    private async void OnDeleteRowsClick(object sender, RoutedEventArgs e) => await StructureAsync(merge: false);

    private async Task StructureAsync(bool merge)
    {
        var document = _current;
        var rows = RowList.SelectedItems.OfType<WorkspaceRow>().Select(row => row.RowId).ToList();
        if (document is null || rows.Count == 0) return;
        if (merge && rows.Count < 2) { ShowNotice("合并至少需要选择两行字幕。", InfoBarSeverity.Warning); return; }
        if (!CommitDraftsFirst()) return;
        var text = merge
            ? $"把选中的 {rows.Count} 行合并为一条（时间码取首行开始到末行结束，中间未选中的行也一并并入）；行号会重新编号，译文改为拼接，撤销历史清空。\n这只改变工作文档，导出后才写入 SRT 文件。"
            : $"删除选中的 {rows.Count} 行字幕；行号会重新编号，撤销历史清空。\n这只改变工作文档，不会修改磁盘上的 SRT，导出后才写入文件。";
        if (!await PageKit.ConfirmAsync(XamlRoot, merge ? "合并字幕行？" : "删除字幕行？", text, merge ? "合并" : "删除")) return;
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync(merge ? "documents.merge_rows" : "documents.delete_rows",
                new { document_id = document.Id, row_ids = rows }, mutation: true);
            ApplySummary(result.Obj("document"));
            // Row ids are renumbered: the old window is not meaningful any more, the file is shown again from the top.
            await LoadRowsAsync();
            ShowNotice(merge ? $"已合并 {result.Int("merged_count")} 行。" : $"已删除 {result.Int("removed")} 行，剩余 {result.Obj("document").Int("row_count")} 行。", InfoBarSeverity.Success);
        });
    }
}
