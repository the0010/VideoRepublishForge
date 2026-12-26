using System.Diagnostics;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using Windows.ApplicationModel.DataTransfer;
using Windows.System;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Synthetic subtitle editor prototype (plan 5.3). Everything is generated in memory; nothing is
/// read from disk, no business process is started. The page is cached so switching pages keeps the
/// document, selection and scroll position.
/// </summary>
public sealed partial class TranslationPage : Page
{
    private readonly SubtitleDocumentSession _session = new();
    private readonly DispatcherTimer _incomingTimer = new() { Interval = TimeSpan.FromMilliseconds(100) };
    private IReadOnlyList<IncomingItem> _pendingBatch = Array.Empty<IncomingItem>();
    private bool _loadedOnce;
    private bool _busy;
    private int _rowCount;
    private long _generateMs;
    private long _viewModelMs;
    private long _firstLayoutMs = -1;
    private Stopwatch? _layoutWatch;

    public TranslationPage()
    {
        InitializeComponent();
        NavigationCacheMode = Microsoft.UI.Xaml.Navigation.NavigationCacheMode.Required;

        _session.VisibleReplaced += OnVisibleReplaced;
        _session.Changed += (_, _) => UpdateStatus();
        _incomingTimer.Tick += OnIncomingTick;
        RowList.LayoutUpdated += OnRowListLayoutUpdated;
        Loaded += OnPageLoaded;
        Unloaded += (_, _) => StopIncoming();
    }

    private async void OnPageLoaded(object sender, RoutedEventArgs e)
    {
        if (_loadedOnce)
        {
            return;
        }

        _loadedOnce = true;
        await GenerateAsync(1_000);
    }

    // ---- Data generation --------------------------------------------------------------------

    private async void OnGenerateClick(object sender, RoutedEventArgs e)
    {
        var count = 1_000;
        if (SizeBox.SelectedItem is ComboBoxItem item
            && int.TryParse(item.Tag as string, out var parsed))
        {
            count = parsed;
        }

        await GenerateAsync(count);
    }

    private async Task GenerateAsync(int count)
    {
        if (_busy)
        {
            return;
        }

        _busy = true;
        GenerateButton.IsEnabled = false;
        StopIncoming();
        ShowOperation($"正在生成 {count:N0} 行合成数据…");

        var watch = Stopwatch.StartNew();
        var rows = await Task.Run(() => SyntheticSubtitleGenerator.Generate(count));
        _generateMs = watch.ElapsedMilliseconds;

        watch.Restart();
        _rowCount = count;
        _firstLayoutMs = -1;
        FilterBox.SelectedIndex = 0;
        _session.Load(rows);
        _viewModelMs = watch.ElapsedMilliseconds;

        _busy = false;
        GenerateButton.IsEnabled = true;
        ShowOperation($"已生成 {count:N0} 行（生成 {_generateMs} ms，视图模型 {_viewModelMs} ms）");
        UpdateStatus();
    }

    private void OnVisibleReplaced(object? sender, EventArgs e)
    {
        _layoutWatch = Stopwatch.StartNew();
        RowList.ItemsSource = _session.Visible;
        UpdateStatus();
    }

    private void OnRowListLayoutUpdated(object? sender, object e)
    {
        if (_layoutWatch is null)
        {
            return;
        }

        _firstLayoutMs = _layoutWatch.ElapsedMilliseconds;
        _layoutWatch = null;
        UpdateStatus();
    }

    // ---- Toolbar handlers -------------------------------------------------------------------

    private void OnFilterChanged(object sender, SelectionChangedEventArgs e)
    {
        if (!_loadedOnce)
        {
            return;
        }

        _session.CommitAllDrafts();
        _session.Filter = FilterBox.SelectedIndex switch
        {
            1 => SubtitleFilter.EmptyTranslation,
            2 => SubtitleFilter.InvalidTimeCode,
            _ => SubtitleFilter.All,
        };
    }

    private void OnUndoClick(object sender, RoutedEventArgs e)
    {
        var label = _session.Undo();
        ShowOperation(label is null ? "没有可撤销的操作" : $"已撤销：{label}");
    }

    private void OnRedoClick(object sender, RoutedEventArgs e)
    {
        var label = _session.Redo();
        ShowOperation(label is null ? "没有可重做的操作" : $"已重做：{label}");
    }

    private void OnMergeClick(object sender, RoutedEventArgs e)
    {
        ShowOperation(_session.MergeRows(SelectedRows()).Message);
    }

    private async void OnDeleteClick(object sender, RoutedEventArgs e)
    {
        var selection = SelectedRows();
        if (selection.Count == 0)
        {
            ShowOperation("请先选中要删除的行");
            return;
        }

        var dialog = HostUi.CreateDialog(XamlRoot, $"删除选中的 {selection.Count} 行？",
            "只影响当前的合成文档，可通过“撤销”恢复。", primary: "删除", close: "取消");

        if (await dialog.ShowAsync() == ContentDialogResult.Primary)
        {
            ShowOperation(_session.DeleteRows(selection).Message);
        }
    }

    private async void OnFillClick(object sender, RoutedEventArgs e)
    {
        string text;
        try
        {
            var content = Clipboard.GetContent();
            if (!content.Contains(StandardDataFormats.Text))
            {
                ShowOperation("剪贴板没有文本");
                return;
            }

            text = await content.GetTextAsync();
        }
        catch (Exception ex)
        {
            ShowOperation($"读取剪贴板失败：{ex.Message}");
            return;
        }

        var lines = text.Replace("\r\n", "\n").Split('\n').ToList();
        if (lines.Count > 1 && lines[^1].Length == 0)
        {
            lines.RemoveAt(lines.Count - 1);
        }

        ShowOperation(_session.FillTranslations(SelectedRows(), lines).Message);
    }

    private void OnFindKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key == VirtualKey.Enter)
        {
            e.Handled = true;
            FindNext();
        }
    }

    private void OnFindClick(object sender, RoutedEventArgs e) => FindNext();

    private void FindNext()
    {
        var current = RowList.SelectedItems.Count > 0
            ? RowList.SelectedItems[RowList.SelectedItems.Count - 1] as SubtitleRowViewModel
            : null;
        var found = _session.FindNext(FindBox.Text, current);
        if (found is null)
        {
            ShowOperation("没有找到匹配的行");
            return;
        }

        SelectAndReveal(found);
        ShowOperation($"已定位到第 {found.Number} 行");
    }

    private void OnGotoClick(object sender, RoutedEventArgs e)
    {
        if (double.IsNaN(GotoBox.Value))
        {
            ShowOperation("请输入要跳转的行号");
            return;
        }

        var found = _session.FindByNumber((int)GotoBox.Value);
        if (found is null)
        {
            ShowOperation("当前视图中没有该行号（可能被筛选隐藏或已删除）");
            return;
        }

        SelectAndReveal(found);
        ShowOperation($"已跳转到第 {found.Number} 行");
    }

    private void SelectAndReveal(SubtitleRowViewModel row)
    {
        RowList.SelectedItem = row;
        RowList.ScrollIntoView(row, ScrollIntoViewAlignment.Leading);
    }

    private void OnCopyDiagnosticsClick(object sender, RoutedEventArgs e)
    {
        var package = new DataPackage();
        package.SetText(BuildDiagnostics());
        Clipboard.SetContent(package);
        ShowOperation("性能诊断已复制到剪贴板（未写入任何文件）");
    }

    // ---- Simulated incremental translation --------------------------------------------------

    private void OnIncomingToggled(object sender, RoutedEventArgs e)
    {
        if (IncomingToggle.IsChecked == true)
        {
            _pendingBatch = Array.Empty<IncomingItem>();
            _session.ResetIncomingCursor();
            _incomingTimer.Start();
            ShowOperation("模拟翻译增量：开始（每 100 ms 一批，20 行；编辑过的行会拒绝过期结果）");
        }
        else
        {
            StopIncoming();
            ShowOperation("模拟翻译增量：已停止");
        }
    }

    private void OnIncomingTick(object? sender, object e)
    {
        // Results issued on the previous tick "arrive" now; rows edited in between reject them.
        if (_pendingBatch.Count > 0)
        {
            _session.ApplyIncomingBatch(_pendingBatch);
        }

        _pendingBatch = _session.PrepareIncomingBatch(20);
        if (_pendingBatch.Count == 0 && _session.IncomingExhausted)
        {
            StopIncoming();
            ShowOperation($"模拟翻译增量：已完成（应用 {_session.IncomingApplied}，拒绝过期 {_session.IncomingRejected}）");
        }
    }

    private void StopIncoming()
    {
        _incomingTimer.Stop();
        if (_pendingBatch.Count > 0)
        {
            _session.ApplyIncomingBatch(_pendingBatch);
            _pendingBatch = Array.Empty<IncomingItem>();
        }

        if (IncomingToggle.IsChecked == true)
        {
            IncomingToggle.IsChecked = false;
        }
    }

    // ---- Status -----------------------------------------------------------------------------

    private void OnSelectionChanged(object sender, SelectionChangedEventArgs e) => UpdateStatus();

    private List<SubtitleRowViewModel> SelectedRows()
    {
        return RowList.SelectedItems.OfType<SubtitleRowViewModel>().ToList();
    }

    private void ShowOperation(string message) => OperationText.Text = message;

    private void UpdateStatus()
    {
        var selected = RowList.SelectedItems.Count;
        StatusText.Text =
            $"共 {_session.TotalCount:N0} 行，显示 {_session.Visible.Count:N0} 行，选中 {selected} 行 · "
            + $"撤销栈 {_session.UndoCount} / 重做栈 {_session.RedoCount} · "
            + $"自动结果：应用 {_session.IncomingApplied}，拒绝过期 {_session.IncomingRejected}";

        UndoButton.IsEnabled = _session.UndoCount > 0;
        RedoButton.IsEnabled = _session.RedoCount > 0;
        MergeButton.IsEnabled = selected >= 2;
        DeleteButton.IsEnabled = selected >= 1;
        FillButton.IsEnabled = selected >= 1;
        EmptyHint.Visibility = _session.Visible.Count == 0 ? Visibility.Visible : Visibility.Collapsed;

        PerfText.Text = BuildDiagnostics();
    }

    private string BuildDiagnostics()
    {
        using var process = Process.GetCurrentProcess();
        var workingSet = process.WorkingSet64 / (1024.0 * 1024.0);
        var managed = GC.GetTotalMemory(false) / (1024.0 * 1024.0);
        var layout = _firstLayoutMs < 0 ? "测量中" : $"{_firstLayoutMs} ms";
        return $"性能（{_rowCount:N0} 行）：生成 {_generateMs} ms · 视图模型 {_viewModelMs} ms · "
            + $"绑定后首次布局 {layout} · 工作集 {workingSet:F0} MB · 托管堆 {managed:F0} MB";
    }
}
