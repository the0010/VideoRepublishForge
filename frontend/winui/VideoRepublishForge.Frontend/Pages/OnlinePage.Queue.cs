using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Windows.System;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// The download queue of the online page: the rows, the commands of the selection and of the whole queue, the host's paging, filter and search.
/// Pause, continue, stop and cancel are the host's; a command names its tasks in one request (<c>task_ids</c>) and the host answers once.
/// </summary>
public sealed partial class OnlinePage
{
    private const int BatchSize = 200;

    private static readonly (string Value, string Label)[] StateFilters =
    {
        ("all", "全部状态"), ("running", "下载中"), ("queued", "等待中"), ("paused", "已暂停 / 可续传"),
        ("completed", "已完成"), ("failed", "失败"), ("cancelled", "已取消"),
    };

    private static readonly (string Value, string Label)[] SortModes = { ("added", "添加顺序"), ("title", "标题排序"), ("state", "按状态排序") };

    private readonly DispatcherTimer _searchTimer = new() { Interval = TimeSpan.FromMilliseconds(400) };
    private readonly HashSet<string> _interrupting = new();
    private Dictionary<string, int> _counts = new();
    private string _filterKey = string.Empty;
    private int _taskOffset;
    private int _previousTaskOffset = -1;
    private int _nextTaskOffset = -1;
    private bool _changingTaskPage;
    private int _taskTotal;

    private IReadOnlyList<OnlineTaskItem> SelectedTasks => TaskList.SelectedItems.OfType<OnlineTaskItem>().ToList();

    // ---- snapshot --------------------------------------------------------------------------
    private void ApplyTasks(JsonElement snapshot, bool fromEvent)
    {
        var total = snapshot.Int("task_total");
        _taskTotal = (int)total;
        var offset = (int)snapshot.Int("task_offset");
        if (!fromEvent || (!_changingTaskPage && (offset == _taskOffset || _taskOffset >= total)))
        {
            _taskOffset = offset;
            _previousTaskOffset = (int)snapshot.Int("task_previous_offset", -1);
            _nextTaskOffset = (int)snapshot.Int("task_next_offset", -1);
            SyncTasks(snapshot.Items("tasks"));
            var matched = snapshot.Int("task_matched", total);
            TaskPageText.Text = total == 0 ? string.Empty
                : matched == 0 ? $"没有匹配的任务（队列共 {total} 项）"
                : $"第 {offset + 1}–{offset + _tasks.Count} 项，共 {matched} 项" + (matched != total ? $"（队列共 {total} 项）" : string.Empty);
            // Paging belongs to the bottom status row and shows only when the host has more than one page.
            TaskPageText.Visibility = TaskPageText.Text.Length > 0 && (_previousTaskOffset >= 0 || _nextTaskOffset >= 0 || matched == 0) ? Visibility.Visible : Visibility.Collapsed;
            PreviousTasksButton.Visibility = NextTasksButton.Visibility = _previousTaskOffset >= 0 || _nextTaskOffset >= 0 ? Visibility.Visible : Visibility.Collapsed;
        }
        if (total > 0 && _tasks.Count == 0) { EmptyTasks.Message = "没有匹配的下载任务"; EmptyTasks.Hint = "换一个状态筛选或搜索词试试。"; EmptyTasks.ActionText = string.Empty; }
        else { EmptyTasks.Message = "下载队列是空的"; EmptyTasks.Hint = "在左侧解析链接，再选择参数加入下载队列。"; EmptyTasks.ActionText = "去解析链接"; }
        _counts = snapshot.Obj("counts").ValueKind == JsonValueKind.Object
            ? snapshot.Obj("counts").EnumerateObject().Where(p => p.Value.ValueKind == JsonValueKind.Number).ToDictionary(p => p.Name, p => p.Value.GetInt32())
            : new Dictionary<string, int>();
        Tabs.SetHeader(1, QueueText.QueueTab((int)total));
        QueueTitle.Text = $"下载队列 · {total}";
        QueueSummary.Text = total == 0 ? "暂无下载任务" : string.Join(" · ", new[]
        {
            $"共 {total} 项", $"等待 {OnlineRows.FilterCount("queued", _counts)}", $"下载中 {OnlineRows.FilterCount("running", _counts)}",
            $"已暂停 / 可续传 {OnlineRows.FilterCount("paused", _counts)}", $"已完成 {OnlineRows.FilterCount("completed", _counts)}",
            $"失败 {OnlineRows.FilterCount("failed", _counts)}",
        });
        RefreshFilterLabels();
    }

    /// <summary>The filter shows how many tasks each state has. The list is rebuilt only when a label changed, so an open drop-down stays open.</summary>
    private void RefreshFilterLabels()
    {
        var labels = StateFilters.Select(filter => OnlineRows.FilterLabel(filter.Label, OnlineRows.FilterCount(filter.Value, _counts))).ToList();
        var key = string.Join("|", labels);
        if (key == _filterKey) return;
        _filterKey = key;
        var keep = (StateFilterBox.SelectedItem as ChoiceItem)?.Value ?? "all";
        var items = StateFilters.Select((filter, index) => new ChoiceItem(filter.Value, labels[index])).ToList();
        var before = _suppress;
        _suppress = true;
        StateFilterBox.ItemsSource = items;
        StateFilterBox.SelectedItem = items.First(item => item.Value == keep);
        _suppress = before;
        UpdateFilterButton();
    }

    private void SyncTasks(IReadOnlyList<JsonElement> rows)
    {
        var selected = TaskList.SelectedItems.OfType<OnlineTaskItem>().Select(item => item.Id).ToHashSet();
        var ids = rows.Select(row => row.Str("task_id")).ToList();
        if (_tasks.Select(item => item.Id).SequenceEqual(ids))
        {
            for (var i = 0; i < rows.Count; i++) _tasks[i].Update(rows[i]);
        }
        else
        {
            _suppress = true;
            _tasks.Clear();
            foreach (var row in rows)
            {
                var item = OnlineTaskItem.From(row);
                item.PrimaryRequested = OnRowPrimary;
                item.MenuRequested = OnRowMenu;
                _tasks.Add(item);
            }
            foreach (var item in _tasks.Where(item => selected.Contains(item.Id))) TaskList.SelectedItems.Add(item);
            _suppress = false;
        }
        EmptyTasks.Visibility = _tasks.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    // ---- view: filter, search, page -------------------------------------------------------
    private async void OnPreviousTasksClick(object sender, RoutedEventArgs e) => await ChangeTaskPageAsync(_previousTaskOffset);
    private async void OnNextTasksClick(object sender, RoutedEventArgs e) => await ChangeTaskPageAsync(_nextTaskOffset);

    private async Task ChangeTaskPageAsync(int offset)
    {
        if (offset < 0) return;
        _changingTaskPage = true;
        try
        {
            await RunAsync(async () => ApplySnapshot(await App.Bridge!.RequestAsync("online.task_page", TaskViewArgs(offset), mutation: true)));
        }
        finally { _changingTaskPage = false; UpdateAvailability(); }
    }

    private object TaskViewArgs(int offset) => new
    {
        offset,
        state_filter = (StateFilterBox.SelectedItem as ChoiceItem)?.Value ?? "all",
        query = SearchBox.Text.Trim(),
        sort = (SortBox.SelectedItem as ChoiceItem)?.Value ?? "added",
    };

    private bool ViewReady => _optionsLoaded && App.Bridge?.IsConnected == true;

    private async void OnTaskViewChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppress) return;
        if (ReferenceEquals(sender, StateFilterBox))
        {
            UpdateFilterButton();
            if (_filterDrawerOpen) SetFilterDrawer(false);
        }
        if (ViewReady) await ApplyTaskViewAsync();
    }

    private void OnSearchTextChanged(object sender, TextChangedEventArgs e)
    {
        if (!ViewReady) return;
        _searchTimer.Stop();
        _searchTimer.Start();
    }

    /// <summary>The host narrows and orders the queue (it holds all of it); the page shows the first matching page.</summary>
    private async Task ApplyTaskViewAsync()
    {
        _changingTaskPage = true;
        try
        {
            await RunAsync(async () => ApplySnapshot(await App.Bridge!.RequestAsync("online.task_page", TaskViewArgs(0), mutation: true)));
        }
        finally { _changingTaskPage = false; UpdateAvailability(); }
    }

    private void OnTaskSelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (!_suppress) UpdateAvailability();
    }

    private void UpdateFilterButton()
    {
        var choice = StateFilterBox.SelectedItem as ChoiceItem;
        QueueFilterButton.Content = choice?.Value == "all" ? $"全部（{_taskTotal}）" : choice?.Label ?? "全部";
    }

    private void OnSelectVisibleClick(object sender, RoutedEventArgs e)
    {
        _suppress = true;
        try
        {
            foreach (var task in _tasks)
                if (!TaskList.SelectedItems.Contains(task)) TaskList.SelectedItems.Add(task);
        }
        finally { _suppress = false; }
        UpdateAvailability();
    }

    private void OnDeselectClick(object sender, RoutedEventArgs e)
    {
        TaskList.SelectedItems.Clear();
        UpdateAvailability();
    }

    // ---- sending commands --------------------------------------------------------------------
    /// <summary>
    /// Sends one command for several tasks. The host takes up to 200 ids in a request and answers once with a result for each; a host that
    /// does not know <c>task_ids</c> (it asks for a <c>task_id</c>) gets one request per task instead. A task that refuses does not stop the others.
    /// </summary>
    private async Task<(JsonElement Last, List<(string Id, bool Ok, string Error)> Results)> SendBatchAsync(
        string method, IReadOnlyList<OnlineTaskItem> targets, Dictionary<string, object?>? extra = null)
    {
        var results = new List<(string Id, bool Ok, string Error)>();
        JsonElement last = default;
        var ids = targets.Select(task => task.Id).Distinct().ToList();
        foreach (var chunk in ids.Chunk(BatchSize))
        {
            try
            {
                var payload = new Dictionary<string, object?>(extra ?? new Dictionary<string, object?>()) { ["task_ids"] = chunk };
                var reply = await App.Bridge!.RequestAsync(method, payload, mutation: true, timeout: TimeSpan.FromSeconds(30));
                foreach (var item in reply.Items("results")) results.Add((item.Str("task_id"), item.Bool("ok"), item.Str("error")));
                last = reply;
            }
            catch (BridgeProtocolException ex) when (ex.Code is "task_not_found" or "invalid_argument")
            {
                foreach (var id in chunk)
                {
                    try
                    {
                        var payload = new Dictionary<string, object?>(extra ?? new Dictionary<string, object?>()) { ["task_id"] = id };
                        last = await App.Bridge!.RequestAsync(method, payload, mutation: true, timeout: TimeSpan.FromSeconds(30));
                        results.Add((id, true, string.Empty));
                    }
                    catch (BridgeProtocolException single) { results.Add((id, false, single.Message)); }
                }
            }
        }
        return (last, results);
    }

    private void ReportRefused(List<(string Id, bool Ok, string Error)> results, string what)
    {
        var refused = results.Where(item => !item.Ok).ToList();
        if (refused.Count == 0) return;
        Say($"{refused.Count} 个任务没有{what}：{refused[0].Error}", InfoBarSeverity.Warning);
    }

    private async Task CommandAsync(string method, IReadOnlyList<OnlineTaskItem> targets, string what, Dictionary<string, object?>? extra = null, string? done = null)
    {
        if (targets.Count == 0) return;
        await RunAsync(async () =>
        {
            var (last, results) = await SendBatchAsync(method, targets, extra);
            if (last.ValueKind == JsonValueKind.Object) ApplySnapshot(last.Obj("snapshot"));
            ReportRefused(results, what);
            if (done is not null && results.Any(item => item.Ok)) Say(done, InfoBarSeverity.Informational);
        });
    }

    /// <summary>
    /// Stop / cancel must never wait behind the page's busy gate (an earlier save or parse in flight would swallow the click). A task
    /// already being interrupted is skipped, so a double click does not send the command twice; nothing is shown as stopped until the
    /// host's snapshot says so.
    /// </summary>
    private async Task InterruptSelectedAsync(string method, Func<OnlineTaskItem, bool> applies)
    {
        var targets = SelectedTasks.Where(applies).Where(task => _interrupting.Add(task.Id)).ToList();
        if (targets.Count == 0) return;
        try
        {
            await PageKit.RunImmediate(async () =>
            {
                var (last, results) = await SendBatchAsync(method, targets);
                if (last.ValueKind == JsonValueKind.Object) ApplySnapshot(last.Obj("snapshot"));
                ReportRefused(results, "停下");
            }, message => Say(message, InfoBarSeverity.Error));
        }
        finally
        {
            foreach (var task in targets) _interrupting.Remove(task.Id);
        }
    }

    // ---- commands of the selection -----------------------------------------------------------
    private enum PauseMode { None, Pause, Resume }

    /// <summary>The primary command follows the selection: pause what runs; when nothing can be paused, continue what is paused.</summary>
    private static PauseMode ModeOf(IReadOnlyList<OnlineTaskItem> tasks) =>
        tasks.Any(task => task.CanPause) ? PauseMode.Pause : tasks.Any(task => task.CanResume) ? PauseMode.Resume : PauseMode.None;

    private async void OnPauseResumeClick(object sender, RoutedEventArgs e)
    {
        var tasks = SelectedTasks;
        switch (ModeOf(tasks))
        {
            case PauseMode.Pause: await CommandAsync("online.pause", tasks.Where(task => task.CanPause).ToList(), "暂停"); break;
            case PauseMode.Resume: await CommandAsync("online.resume", tasks.Where(task => task.CanResume).ToList(), "继续"); break;
        }
    }

    private async void OnSuspendClick(object sender, RoutedEventArgs e) => await InterruptSelectedAsync("online.suspend", item => item.CanSuspend);

    private async void OnRetryClick(object sender, RoutedEventArgs e) =>
        await CommandAsync("online.retry", SelectedTasks.Where(task => task.CanRetry).ToList(), "继续");

    private async void OnRetryNoCookieClick(object sender, RoutedEventArgs e) =>
        await CommandAsync("online.retry", SelectedTasks.Where(task => task.CanRetry).ToList(), "重试",
            new Dictionary<string, object?> { ["use_cookies"] = false }, "已不用 Cookie 重试所选任务。");

    private async void OnReparseClick(object sender, RoutedEventArgs e) =>
        await CommandAsync("online.reparse", SelectedTasks.Where(task => task.CanRetry).ToList(), "重新解析", null,
            "正在重新解析所选任务的链接；成功后会按原先的画质/音轨选择继续下载，选择已不可用时会提示重新添加。");

    private async void OnRemoveClick(object sender, RoutedEventArgs e) =>
        await CommandAsync("online.remove", SelectedTasks.Where(task => task.CanRemove).ToList(), "移除");

    private async void OnRemoveWithCacheClick(object sender, RoutedEventArgs e)
    {
        var targets = SelectedTasks.Where(task => task.CanRemove).ToList();
        if (targets.Count == 0) return;
        var dialog = HostUi.CreateDialog(XamlRoot, $"移除 {targets.Count} 个任务并删除断点缓存？",
            "只会删除这些任务各自的未完成下载缓存，已完成的媒体文件和其他文件不会被删除；删除后无法续传。",
            primary: "移除并删除缓存", close: "返回");
        if (await dialog.ShowAsync() == ContentDialogResult.Primary)
            await CommandAsync("online.remove", targets, "移除", new Dictionary<string, object?> { ["delete_cache"] = true });
    }

    private async void OnCancelTaskClick(object sender, RoutedEventArgs e)
    {
        var targets = SelectedTasks.Where(item => item.CanCancel).ToList();
        if (targets.Count == 0) return;
        var dialog = HostUi.CreateDialog(XamlRoot, $"取消 {targets.Count} 个下载？",
            "取消会丢弃已下载的临时数据，不能恢复。如果只想暂时停下并保留进度，请用“停止并保留”。",
            primary: "取消并丢弃", close: "返回");
        if (await dialog.ShowAsync() == ContentDialogResult.Primary) await InterruptSelectedAsync("online.cancel", item => item.CanCancel);
    }

    private async void OnDetailsClick(object sender, RoutedEventArgs e)
    {
        var task = SelectedTasks.FirstOrDefault();
        if (task is null) return;
        try
        {
            var details = await App.Bridge!.RequestAsync("online.task_details", new { task_id = task.Id });
            var text = details.Str("text");
            var dialog = HostUi.CreateDialog(XamlRoot, "下载任务详情",
                new ScrollViewer
                {
                    MaxHeight = 420,
                    Content = new TextBlock { Text = text, TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true },
                },
                primary: "复制全部", close: "关闭");
            if (await dialog.ShowAsync() == ContentDialogResult.Primary)
            {
                var package = new Windows.ApplicationModel.DataTransfer.DataPackage();
                package.SetText(text);
                Windows.ApplicationModel.DataTransfer.Clipboard.SetContent(package);
                Say("任务详情已复制到剪贴板。", InfoBarSeverity.Success);
            }
        }
        catch (Exception ex) { Say($"无法读取任务详情：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
    }

    private async void OnImportSubtitleClick(object sender, RoutedEventArgs e)
    {
        var task = SelectedTasks.FirstOrDefault(item => item.CanImportSubtitle);
        if (task is null) { Say("请先选中一个已完成并带有在线字幕的任务。", InfoBarSeverity.Warning); return; }
        await RunAsync(async () =>
        {
            var reply = await App.Bridge!.RequestAsync("online.import_subtitle", new { task_id = task.Id, start = false }, mutation: true, timeout: TimeSpan.FromSeconds(60));
            ApplySnapshot(reply.Obj("snapshot"));
            Say(reply.Str("message"), reply.Bool("imported") ? InfoBarSeverity.Success : InfoBarSeverity.Warning);
        });
    }

    private async void OnQueueMediaClick(object sender, RoutedEventArgs e)
    {
        var task = SelectedTasks.FirstOrDefault(item => item.CanQueueMedia);
        if (task is null) { Say("请先选中一个已完成并带有媒体文件的任务。", InfoBarSeverity.Warning); return; }
        await RunAsync(async () =>
        {
            var reply = await App.Bridge!.RequestAsync("online.queue_media", new { task_id = task.Id, start = false }, mutation: true, timeout: TimeSpan.FromSeconds(30));
            ApplySnapshot(reply.Obj("snapshot"));
            Say(reply.Str("message"), reply.Bool("queued") ? InfoBarSeverity.Success : InfoBarSeverity.Warning);
        });
    }

    private void OnRevealClick(object sender, RoutedEventArgs e)
    {
        var task = SelectedTasks.FirstOrDefault();
        if (task is null) return;
        var error = HostUi.Reveal(task.OutputPath.Length > 0 ? task.OutputPath : task.SubtitlePath.Length > 0 ? task.SubtitlePath : task.OutputDir);
        if (error is not null) Say(error, InfoBarSeverity.Warning);
    }

    // ---- commands of the whole queue ---------------------------------------------------------
    private async void OnPauseAllClick(object sender, RoutedEventArgs e) => await BulkAsync("online.pause_all");
    private async void OnResumeAllClick(object sender, RoutedEventArgs e) => await BulkAsync("online.resume_all");
    private async void OnClearFinishedClick(object sender, RoutedEventArgs e) => await BulkAsync("online.remove_finished");

    private async Task BulkAsync(string method) => await RunAsync(async () =>
    {
        ApplySnapshot((await App.Bridge!.RequestAsync(method, new { }, mutation: true, timeout: TimeSpan.FromSeconds(30))).Obj("snapshot"));
    });

    private async void OnClearPartialsClick(object sender, RoutedEventArgs e)
    {
        var dialog = HostUi.CreateDialog(XamlRoot, "清理未完成下载的缓存？",
            "会删除所有已停止、失败或遗留的未完成下载缓存（正在下载的任务不受影响），之后这些任务只能从头下载。",
            primary: "清理缓存", close: "返回");
        if (await dialog.ShowAsync() != ContentDialogResult.Primary) return;
        await RunAsync(async () =>
        {
            var reply = await App.Bridge!.RequestAsync("online.clear_partials", new { }, mutation: true, timeout: TimeSpan.FromSeconds(60));
            ApplySnapshot(reply.Obj("snapshot"));
        });
    }

    // ---- row actions -----------------------------------------------------------------------
    private async void OnRowPrimary(OnlineTaskItem item)
    {
        switch (item.Primary)
        {
            case RowAction.Pause: await CommandAsync("online.pause", new[] { item }, "暂停"); break;
            case RowAction.Resume: await CommandAsync("online.resume", new[] { item }, "继续"); break;
            case RowAction.Retry: await CommandAsync("online.retry", new[] { item }, "继续"); break;
        }
    }

    /// <summary>The row's "…" button: that row becomes the selection (unless it already is part of it) and its menu opens under the button.</summary>
    private void OnRowMenu(OnlineTaskItem item, FrameworkElement anchor)
    {
        if (!TaskList.SelectedItems.Contains(item))
        {
            TaskList.SelectedItems.Clear();
            TaskList.SelectedItems.Add(item);
        }
        TaskMenu.ShowAt(anchor);
    }

    private void OnTaskContextRequested(UIElement sender, ContextRequestedEventArgs e)
    {
        for (var node = e.OriginalSource as DependencyObject; node is not null; node = VisualTreeHelper.GetParent(node))
        {
            if (node is not ListViewItem { Content: OnlineTaskItem hit }) continue;
            if (!TaskList.SelectedItems.Contains(hit))
            {
                TaskList.SelectedItems.Clear();
                TaskList.SelectedItems.Add(hit);
            }
            break;
        }
    }

    private async void OnTaskKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key != VirtualKey.Delete) return;
        e.Handled = true;
        await CommandAsync("online.remove", SelectedTasks.Where(task => task.CanRemove).ToList(), "移除");
    }

    private void OnTaskMenuOpening(object sender, object e) => UpdateMenuItems(App.Bridge?.IsConnected == true, App.Bridge?.IsConnected == true && !_busy && _available, SelectedTasks);

    private void UpdateMenuItems(bool connected, bool free, IReadOnlyList<OnlineTaskItem> tasks)
    {
        DetailsButton.IsEnabled = connected && tasks.Count > 0;
        ImportSubtitleButton.IsEnabled = free && tasks.Any(item => item.CanImportSubtitle);
        QueueMediaButton.IsEnabled = free && tasks.Any(item => item.CanQueueMedia);
        RevealButton.IsEnabled = tasks.Count > 0;
        // Only what can help the failure is offered; "re-parse" stays for any task that may be retried.
        var retryable = tasks.Where(item => item.CanRetry).ToList();
        RetryNoCookieButton.Visibility = retryable.Any(item => item.RecoveryActions.Contains("retry_without_cookies")) ? Visibility.Visible : Visibility.Collapsed;
        RetryNoCookieButton.IsEnabled = free && RetryNoCookieButton.Visibility == Visibility.Visible;
        ReparseButton.IsEnabled = free && retryable.Count > 0;
        RemoveButton.IsEnabled = free && tasks.Any(item => item.CanRemove);
        RemoveCacheButton.IsEnabled = free && tasks.Any(item => item.CanRemove);
        // stop and cancel are interrupting commands: they do not wait for the busy gate (see InterruptSelectedAsync)
        CancelButton.IsEnabled = connected && tasks.Any(item => item.CanCancel);
    }

    private void UpdateQueueAvailability(bool connected, bool free, IReadOnlyList<OnlineTaskItem> tasks)
    {
        var mode = ModeOf(tasks);
        var reachable = mode == PauseMode.Pause ? tasks.Count(task => task.CanPause) : tasks.Count(task => task.CanResume);
        PauseResumeText.Text = mode == PauseMode.Resume ? "继续" : "暂停";
        IconBinding.SetName(PauseResumeIcon, mode == PauseMode.Resume ? "Play" : "Pause");
        AutomationPropertiesName(PauseResumeButton, PauseResumeText.Text);
        PauseResumeButton.IsEnabled = free && mode != PauseMode.None;
        // Stop and cancel are interrupting commands: they do not wait for the busy gate (see InterruptSelectedAsync).
        SuspendButton.IsEnabled = connected && tasks.Any(item => item.CanSuspend);
        RetryButton.IsEnabled = free && tasks.Any(item => item.CanRetry);
        // A stopped download is continued, a failed or cancelled one is tried again.
        RetryText.Text = tasks.Where(item => item.CanRetry).All(item => item.State == "suspended") && tasks.Any(item => item.CanRetry) ? "继续下载" : "重试";
        MoreButton.IsEnabled = tasks.Count > 0;
        QueueMenuButton.IsEnabled = connected;
        SelectionText.Text = tasks.Count == 0 ? string.Empty
            : mode == PauseMode.None ? $"已选 {tasks.Count} 项" : QueueText.SelectionScope(tasks.Count, reachable, mode == PauseMode.Pause ? "暂停" : "继续");
        SelectionText.Visibility = tasks.Count == 0 ? Visibility.Collapsed : Visibility.Visible;
        BatchToolbar.Visibility = tasks.Count == 0 ? Visibility.Collapsed : Visibility.Visible;
        SelectVisibleButton.IsEnabled = _tasks.Count > 0;
        StateFilterBox.IsEnabled = connected && _available;
        SearchBox.IsEnabled = connected && _available;
        SortBox.IsEnabled = connected && _available;
        PreviousTasksButton.IsEnabled = free && !_changingTaskPage && _previousTaskOffset >= 0;
        NextTasksButton.IsEnabled = free && !_changingTaskPage && _nextTaskOffset >= 0;
        PauseAllButton.IsEnabled = free;
        ResumeAllButton.IsEnabled = free;
        ClearFinishedButton.IsEnabled = free && OnlineRows.FilterCount("completed", _counts) > 0;
        ClearPartialsButton.IsEnabled = free;
        UpdateMenuItems(connected, free, tasks);
    }
}
