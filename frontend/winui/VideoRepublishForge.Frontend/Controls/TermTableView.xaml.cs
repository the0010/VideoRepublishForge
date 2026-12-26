using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// The editable view of one <see cref="TermDraftTable"/>: tools, a virtualized table (no paging), the status line and the commit bar.
/// Editing the draft (add, delete, move, enable, search, select) is done here; everything that talks to the host (save, discard,
/// import, export, replace) is raised as an event for the page. Clicking or focusing any cell of a row selects the row, so the
/// row operations always act on what the user sees as selected (Ctrl or Shift adds to the selection). Delete removes the selected rows
/// from the draft and Alt+Up / Alt+Down move one (nothing is saved before "确定").
/// </summary>
public sealed partial class TermTableView : UserControl
{
    private static readonly KeyChord MoveUp = new("Up", Alt: true);
    private static readonly KeyChord MoveDown = new("Down", Alt: true);

    private bool _loaded;
    private bool _loadFailed;
    private bool _translationBusy;
    private bool _connected = true;

    public TermTableView(TermDraftTable table, string help)
    {
        Table = table;
        InitializeComponent();
        HelpText.Text = help;
        List.ItemsSource = table.Visible;
        UpButton.Visibility = DownButton.Visibility = table.Ordered ? Visibility.Visible : Visibility.Collapsed;
        TargetHeader.Text = table.WarnEmptyTarget ? "目标（空目标会删除命中的文本）" : "译名（可留空）";
        table.Changed += Refresh;
        var scope = "terms." + table.Name;
        KeyboardMap.Bind(List, scope, "delete-rows", KeyChords.Delete, () => DeleteSelected());
        if (table.Ordered)
        {
            KeyboardMap.Bind(List, scope, "move-up", MoveUp, () => Move(-1));
            KeyboardMap.Bind(List, scope, "move-down", MoveDown, () => Move(1));
        }
        Refresh();
    }

    public TermDraftTable Table { get; }

    public event Func<Task>? CommitRequested;
    public event Func<Task>? DiscardRequested;
    public event Func<Task>? ImportRequested;

    /// <summary>"table" or "document".</summary>
    public event Func<string, Task>? ExportRequested;
    public event Func<Task>? ReplaceFileRequested;

    /// <summary>A short message for the page's notice (the view has no notice of its own).</summary>
    public event Action<string, InfoBarSeverity>? Message;

    /// <summary>The rows the user selected, in table order.</summary>
    public IReadOnlyList<TermDraftRow> SelectedRows => List.SelectedItems.OfType<TermDraftRow>().ToList();

    public bool IsLocked => _loadFailed || _translationBusy;

    /// <summary>Clears the search box (after a reset of the draft to the saved table).</summary>
    public void ResetSearch()
    {
        if (SearchBox.Text.Length > 0) SearchBox.Text = string.Empty;
        Table.Query = string.Empty;
    }

    /// <summary>The first load finished (until then the status line says "正在读取…").</summary>
    public void MarkLoaded()
    {
        _loaded = true;
        Refresh();
    }

    /// <summary>
    /// Why the table may not be edited right now. <paramref name="loadFailed"/>: the saved table could not be read completely, so it
    /// stays read-only until a complete file replaces it. <paramref name="translationBusy"/>: a translation is running and the host refuses
    /// edits. <paramref name="connected"/>: without the host nothing can be saved.
    /// </summary>
    public void SetState(bool loadFailed, bool translationBusy, bool connected = true)
    {
        _loadFailed = loadFailed;
        _translationBusy = translationBusy;
        _connected = connected;
        Table.SetLocked(IsLocked);
        Refresh();
    }

    // ---- display ---------------------------------------------------------------------------------------------------
    public void Refresh()
    {
        var locked = IsLocked;
        var selected = List.SelectedItems.Count;
        AddButton.IsEnabled = !locked;
        DeleteButton.IsEnabled = !locked && selected > 0;
        SelectAllButton.IsEnabled = Table.Visible.Count > 0;
        var single = selected == 1;
        UpButton.IsEnabled = DownButton.IsEnabled = !locked && single && Table.Ordered && !Table.Searching;
        EnableHeader.IsEnabled = !locked && Table.Count > 0;
        EnableHeader.IsChecked = Table.AllEnabled;
        ConflictText.Text = Table.ConflictSummary;
        ConflictText.Visibility = Table.ConflictSummary.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
        CommitButton.IsEnabled = Table.Dirty && !locked && _connected;
        DiscardButton.IsEnabled = Table.Dirty;
        // The host exports what is saved: a pending draft has to be saved or discarded first.
        ExportTableButton.IsEnabled = ExportDocumentButton.IsEnabled = !Table.Dirty;
        var tip = Table.Dirty ? "有未保存的草稿：先点“确定”保存或“取消”丢弃，再导出。" : string.Empty;
        ToolTipService.SetToolTip(ExportTableButton, tip);
        ToolTipService.SetToolTip(ExportDocumentButton, tip);
        ImportButton.IsEnabled = !locked;
        ReplaceFileButton.Visibility = _loadFailed ? Visibility.Visible : Visibility.Collapsed;
        ReplaceFileButton.IsEnabled = !_translationBusy;
        var text = !_loaded ? "正在读取…" : Table.Count == 0 ? "表为空：点“添加一行”或导入文件。" : Table.CountText;
        if (Table.Dirty) text += "；有未保存的修改（点“确定”保存，点“取消”丢弃）";
        if (_loadFailed) text += "；词表加载不完整，已进入只读模式——请用文件替换它来恢复写入";
        else if (_translationBusy) text += "；翻译进行中，暂时不能修改";
        StatusText.Text = text;
    }

    // ---- selection: any cell selects its row ------------------------------------------------------------------------------
    private void OnSelectionChanged(object sender, SelectionChangedEventArgs e) => Refresh();

    /// <summary>Focus moving into any cell (text box or check box) of a row bubbles up to the list: that row becomes the selection.</summary>
    private void OnListGotFocus(object sender, RoutedEventArgs e) => SelectOwnerRow(e.OriginalSource);

    private void SelectOwnerRow(object source)
    {
        if (source is not FrameworkElement { DataContext: TermDraftRow row } || List.SelectedItems.Contains(row)) return;
        var additive = IsDown(Windows.System.VirtualKey.Control) || IsDown(Windows.System.VirtualKey.Shift);
        if (additive) List.SelectedItems.Add(row);
        else List.SelectedItem = row;
    }

    private static bool IsDown(Windows.System.VirtualKey key) =>
        Microsoft.UI.Input.InputKeyboardSource.GetKeyStateForCurrentThread(key).HasFlag(Windows.UI.Core.CoreVirtualKeyStates.Down);

    // ---- tools -----------------------------------------------------------------------------------------------------------
    private void OnSearchChanged(object sender, TextChangedEventArgs e) => Table.Query = SearchBox.Text;

    private void OnAddClick(object sender, RoutedEventArgs e)
    {
        if (IsLocked) return;
        var row = Table.AddRow();
        if (SearchBox.Text.Length > 0) SearchBox.Text = string.Empty;
        List.SelectedItem = row;
        List.ScrollIntoView(row);
        // The container of a row that was just scrolled in exists after the next layout pass.
        DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, () => FocusSource(row));
    }

    private void FocusSource(TermDraftRow row)
    {
        if (List.ContainerFromItem(row) is DependencyObject container && FindFirst<TextBox>(container) is { } box) box.Focus(FocusState.Programmatic);
    }

    /// <summary>Selects an existing row (for example the first row with an empty source) and puts the cursor in its source cell.</summary>
    public void Reveal(TermDraftRow row)
    {
        if (SearchBox.Text.Length > 0) SearchBox.Text = string.Empty;
        List.SelectedItem = row;
        List.ScrollIntoView(row);
        DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, () => FocusSource(row));
    }

    private static T? FindFirst<T>(DependencyObject root) where T : DependencyObject
    {
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(root); i++)
        {
            var child = VisualTreeHelper.GetChild(root, i);
            if (child is T found) return found;
            if (FindFirst<T>(child) is { } nested) return nested;
        }
        return null;
    }

    private async void OnDeleteClick(object sender, RoutedEventArgs e) => await DeleteSelectedAsync();

    private async void DeleteSelected() => await DeleteSelectedAsync();

    private async Task DeleteSelectedAsync()
    {
        if (IsLocked) return;
        var rows = SelectedRows;
        if (rows.Count == 0)
        {
            Message?.Invoke("请先选中要删除的行（点任意一格即可选中该行，Ctrl 或 Shift 可多选）。", InfoBarSeverity.Informational);
            return;
        }
        if (!await PageKit.ConfirmAsync(XamlRoot, $"从草稿中删除 {rows.Count} 条？", "只是从草稿里删除；点“确定”后才会保存，点“取消”可以恢复。", "删除")) return;
        Table.Remove(rows);
    }

    private void OnSelectAllClick(object sender, RoutedEventArgs e) => List.SelectAll();

    private void OnUpClick(object sender, RoutedEventArgs e) => Move(-1);
    private void OnDownClick(object sender, RoutedEventArgs e) => Move(1);

    private void Move(int delta)
    {
        if (IsLocked || !Table.Ordered) return;
        if (List.SelectedItems.Count != 1 || List.SelectedItem is not TermDraftRow row)
        {
            Message?.Invoke("请先选中一行。", InfoBarSeverity.Informational);
            return;
        }
        var reason = Table.Move(row, delta);
        if (reason is not null) { Message?.Invoke(reason, InfoBarSeverity.Informational); return; }
        List.SelectedItem = row;
        List.ScrollIntoView(row);
    }

    private void OnEnableHeaderClick(object sender, RoutedEventArgs e)
    {
        if (IsLocked) return;
        // A three-state box would cycle through "mixed"; here a click means "all on" unless everything is on already.
        Table.SetAllEnabled(Table.AllEnabled != true);
        EnableHeader.IsChecked = Table.AllEnabled;
    }

    // ---- page commands -----------------------------------------------------------------------------------------------------
    private async void OnCommitClick(object sender, RoutedEventArgs e) { if (CommitRequested is not null) await CommitRequested(); }
    private async void OnDiscardClick(object sender, RoutedEventArgs e) { if (DiscardRequested is not null) await DiscardRequested(); }
    private async void OnImportClick(object sender, RoutedEventArgs e) { if (ImportRequested is not null) await ImportRequested(); }
    private async void OnExportTableClick(object sender, RoutedEventArgs e) { if (ExportRequested is not null) await ExportRequested("table"); }
    private async void OnExportDocumentClick(object sender, RoutedEventArgs e) { if (ExportRequested is not null) await ExportRequested("document"); }
    private async void OnReplaceFileClick(object sender, RoutedEventArgs e) { if (ReplaceFileRequested is not null) await ReplaceFileRequested(); }
}
