using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using Windows.ApplicationModel.DataTransfer;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>The main log region follows the Qt workspace, with a bounded incremental buffer and explicit scope.</summary>
public sealed partial class SpeechPage
{
    private readonly LogBuffer _log = new();
    private IReadOnlyList<string> _lastTail = Array.Empty<string>();
    private bool _logBusy;
    private bool _logAgain;
    private bool _logExpanded = true;
    private bool _followLog = true;
    private bool _logScrollQueued;
    private int _logScopeRevision;
    private ScrollViewer? _logScroll;
    private SpeechQueueItem? _logItemOverride;
    private string _itemLogId = string.Empty;
    private IReadOnlyList<string> _lastItemLines = Array.Empty<string>();

    private bool _logItemScope;

    /// <summary>True while the log shows one file (the selected row, as in Qt); false for the merged log of all files.</summary>
    private bool ItemLogScope => _logItemScope;
    private SpeechQueueItem? CurrentLogItem => _logItemOverride ?? (Tabs.SelectedIndex == 1 ? SelectedPairs : Selected).FirstOrDefault();

    private void ApplyLog(JsonElement snapshot)
    {
        var tail = snapshot.Strings("log");
        var revision = snapshot.Int("revision", -1);
        // The file whose log was shown is gone (removed or no longer selected): fall back to the merged log.
        if (_logItemScope && CurrentLogItem is null) _ = SetLogScopeAsync(false);
        if (ItemLogScope)
        {
            if (revision != _lastRevision) _ = RefreshItemLogAsync();
        }
        else if (tail.Count > 0)
        {
            foreach (var line in LogBuffer.NewLines(_lastTail, tail)) _log.Append(line);
        }
        _lastTail = tail;
        ApplyLogPresentation();
    }

    /// <summary>Selecting a file shows its own log; no selection (or "显示全部") shows the merged log of all files.</summary>
    private void UpdateLogScopeFromSelection()
    {
        var wantItem = CurrentLogItem is not null;
        if (wantItem == _logItemScope)
        {
            if (wantItem) _ = RefreshItemLogAsync();
            ApplyLogPresentation();
            return;
        }
        _ = SetLogScopeAsync(wantItem);
    }

    private async Task SetLogScopeAsync(bool item)
    {
        _logItemScope = item;
        var scopeRevision = ++_logScopeRevision;
        _itemLogId = string.Empty;
        _lastItemLines = Array.Empty<string>();
        ApplyLogPresentation();
        if (!_loadedOnce) return;
        if (item) { await RefreshItemLogAsync(); return; }
        _logItemOverride = null;
        if (App.Bridge?.IsConnected != true) return;
        try
        {
            var lines = (await App.Bridge.RequestAsync("speech.log", new { })).Strings("lines");
            if (ItemLogScope || scopeRevision != _logScopeRevision) return;
            _log.Clear();
            foreach (var line in lines) _log.Append(line);
            _lastTail = lines;
            UpdateDetail();
        }
        catch (Exception ex)
        {
            if (scopeRevision != _logScopeRevision) return;
            _log.Clear();
            _log.Append(HostUi.Describe(ex));
        }
    }

    /// <summary>"显示全部": back to the merged log and drop the file selection, so clicking the same row again selects it afresh.</summary>
    private async void OnLogShowAllClick(object sender, RoutedEventArgs e)
    {
        var before = _suppress;
        _suppress = true;
        try { QueueList.SelectedItems.Clear(); }
        finally { _suppress = before; }
        _logItemOverride = null;
        UpdateDetail();
        UpdateAvailability();
        await SetLogScopeAsync(false);
    }

    private async Task RefreshItemLogAsync()
    {
        if (App.Bridge?.IsConnected != true) return;
        if (_logBusy) { _logAgain = true; return; }
        _logBusy = true;
        try
        {
            do
            {
                _logAgain = false;
                if (!ItemLogScope) return;
                var item = CurrentLogItem;
                if (item is null)
                {
                    _log.Clear();
                    _itemLogId = string.Empty;
                    _lastItemLines = Array.Empty<string>();
                    continue;
                }
                var reply = await App.Bridge.RequestAsync("speech.log", new { item_id = item.Id });
                // A late reply for a previously selected file must not replace the current scope's log.
                if (!ItemLogScope || CurrentLogItem?.Id != item.Id) { _logAgain = ItemLogScope; continue; }
                var lines = reply.Strings("lines");
                if (_itemLogId != item.Id || lines.Count == 0)
                {
                    _log.Clear();
                    _lastItemLines = Array.Empty<string>();
                }
                foreach (var line in LogBuffer.NewLines(_lastItemLines, lines)) _log.Append(line);
                _itemLogId = item.Id;
                _lastItemLines = lines;
                ApplyLogPresentation();
            }
            while (_logAgain);
        }
        catch (Exception ex) { _itemLogId = string.Empty; _log.Clear(); _log.Append(HostUi.Describe(ex)); }
        finally { _logBusy = false; }
    }

    private void OnLogItemsChanged()
    {
        ApplyLogPresentation();
        if (_followLog && _logExpanded) QueueLogScrollToEnd();
    }

    private void ApplyLogPresentation()
    {
        LogList.Visibility = _logExpanded ? Visibility.Visible : Visibility.Collapsed;
        LogScopeText.Text = ItemLogScope ? CurrentLogItem?.Name ?? "所选文件" : "全部（合并）";
        LogShowAllButton.IsEnabled = ItemLogScope;
        LogPlaceholder.Text = !_logExpanded ? "日志已收起，后台持续记录。"
            : ItemLogScope ? CurrentLogItem is { } item ? $"{item.Name} 还没有日志。" : "选择文件以查看该文件的完整日志。"
            : "转录开始后在这里显示运行日志。";
        LogPlaceholder.Visibility = !_logExpanded || _log.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        LogToggleButton.Content = _logExpanded ? "日志 ▾" : "日志 ▸";
        AutomationPropertiesName(LogToggleButton, _logExpanded ? "收起运行日志" : "展开运行日志");
        LogTailButton.Visibility = _logExpanded && !_followLog ? Visibility.Visible : Visibility.Collapsed;
        LogCopyButton.IsEnabled = LogClearButton.IsEnabled = _log.Count > 0;
        UpdateEmptyStates();
    }

    private void OnLogToggleClick(object sender, RoutedEventArgs e)
    {
        if (Tabs.SelectedIndex != 0) Tabs.SelectedIndex = 0;
        _logExpanded = !_logExpanded;
        ApplyLogPresentation();
        if (_logExpanded && _followLog) QueueLogScrollToEnd();
    }

    private void OnLogTailClick(object sender, RoutedEventArgs e)
    {
        _followLog = true;
        ApplyLogPresentation();
        QueueLogScrollToEnd();
    }

    private void OnLogCopyClick(object sender, RoutedEventArgs e)
    {
        var package = new DataPackage();
        package.SetText(_log.ToText());
        Clipboard.SetContent(package);
    }

    private void QueueLogScrollToEnd()
    {
        if (_logScrollQueued) return;
        _logScrollQueued = true;
        DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, () =>
        {
            _logScrollQueued = false;
            if (_logExpanded && _log.Count > 0 && _followLog) LogList.ScrollIntoView(_log.Items[^1]);
        });
    }

    private void OnLogListLoaded(object sender, RoutedEventArgs e)
    {
        _logScroll = FindLogScroll(LogList);
        if (_logScroll is null) return;
        _logScroll.ViewChanged -= OnLogViewChanged;
        _logScroll.ViewChanged += OnLogViewChanged;
        if (_followLog) QueueLogScrollToEnd();
    }

    private void OnLogListUnloaded(object sender, RoutedEventArgs e)
    {
        if (_logScroll is not null) _logScroll.ViewChanged -= OnLogViewChanged;
        _logScroll = null;
    }

    private void OnLogViewChanged(object? sender, ScrollViewerViewChangedEventArgs e)
    {
        if (_logScroll is null || e.IsIntermediate) return;
        var follow = LogBuffer.IsAtTail(_logScroll.VerticalOffset, _logScroll.ViewportHeight, _logScroll.ExtentHeight);
        if (follow == _followLog) return;
        _followLog = follow;
        ApplyLogPresentation();
    }

    private static ScrollViewer? FindLogScroll(DependencyObject root)
    {
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(root); i++)
        {
            var child = VisualTreeHelper.GetChild(root, i);
            if (child is ScrollViewer scroll) return scroll;
            if (FindLogScroll(child) is { } nested) return nested;
        }
        return null;
    }

    /// <summary>Clearing the current scope also clears it on the host, so returning to the page does not restore it.</summary>
    private async void OnLogClearClick(object sender, RoutedEventArgs e)
    {
        if (App.Bridge?.IsConnected != true || _busy) return;
        var item = ItemLogScope ? CurrentLogItem : null;
        if (ItemLogScope && item is null) return;
        var scopeRevision = _logScopeRevision;
        try
        {
            await App.Bridge.RequestAsync("speech.clear_log", HostUi.Args(("item_id", item?.Id)), mutation: true);
            if (scopeRevision != _logScopeRevision || (ItemLogScope && CurrentLogItem?.Id != item?.Id)) return;
            _log.Clear();
            _followLog = true;
            _lastItemLines = Array.Empty<string>();
            if (!ItemLogScope) _lastTail = Array.Empty<string>();
        }
        catch (Exception ex) { Say($"清除日志未完成：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
    }
}
