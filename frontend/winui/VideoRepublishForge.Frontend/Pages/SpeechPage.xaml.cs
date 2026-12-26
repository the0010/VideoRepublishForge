using System.Collections.ObjectModel;
using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using Windows.ApplicationModel.DataTransfer;
using Windows.System;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Speech-to-subtitle workspace. The Python host owns the queue, the frozen run parameters, the component preflight, every worker
/// process and the folder monitor; this page renders its snapshots and sends commands. Business views follow the Qt workspace;
/// SpeechPage.Settings.cs reparents this same page and the existing parameter controls into the settings navigation.
/// </summary>
public sealed partial class SpeechPage : Page
{
    private static readonly string[] MediaExtensions = { ".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac", ".webm", ".mp4", ".mkv", ".mov" };
    private const string AutomationGroup = "自动化";
    private const double FilePaneInlineWidth = 760;

    private readonly ObservableCollection<SpeechQueueItem> _items = new();
    private readonly ObservableCollection<SpeechQueueItem> _pairItems = new();
    private readonly ObservableCollection<PreflightRowItem> _preflight = new();
    private readonly Dictionary<string, string> _textSources = new();
    private bool _loadedOnce;
    private bool _busy;
    private bool _running;
    private bool _stopping;
    private bool _suppress;
    private bool _filePaneInline = true;
    private string _hostSummary = string.Empty;
    private double? _overallPercent;
    private long _lastRevision = -1;

    /// <summary>Sub-navigation (SelectorBar) and the panel it shows.</summary>
    private TabSwitcher Tabs = null!;

    public SpeechPage()
    {
        InitializeComponent();
        // The footer belongs to the workspace's one surface; keep its controls and progress, without another card fill.
        if (StatusBar.Content is Border statusSurface)
        {
            statusSurface.Style = null;
            statusSurface.Background = null;
            statusSurface.BorderThickness = new Thickness(0);
            statusSurface.CornerRadius = new CornerRadius(0);
        }
        InitializeSettingsContent();
        Tabs = new TabSwitcher(TabBar, new UIElement[] { TabQueue, TabAlign });
        Tabs.Changed += _ => OnTabChanged();
        NavigationCacheMode = Microsoft.UI.Xaml.Navigation.NavigationCacheMode.Required;
        QueueList.ItemsSource = _items;
        AlignList.ItemsSource = _pairItems;
        PreflightList.ItemsSource = _preflight;
        LogList.ItemsSource = _log.Items;
        _log.Items.CollectionChanged += (_, _) => OnLogItemsChanged();
        _form.External = ExternalParam;
        _form.Edited += OnParamChanged;
        Loaded += OnLoaded;
        Unloaded += (_, _) =>
        {
            if (App.Bridge is null) return;
            App.Bridge.Disconnected -= OnDisconnected;
            App.Bridge.EventReceived -= OnHostEvent;
        };
        // Shortcuts of this page (KeyChords): Ctrl+O adds media, Ctrl+L opens or closes the log; each only when its button is available.
        KeyboardMap.Bind(this, "speech", "add-media", KeyChords.Open, () =>
        {
            if (_settingsActive) return;
            if (Tabs.SelectedIndex == 1) { if (AddPairButton.IsEnabled) OnAddPairClick(AddPairButton, new RoutedEventArgs()); }
            else if (AddButton.IsEnabled) OnAddClick(AddButton, new RoutedEventArgs());
        });
        KeyboardMap.Bind(this, "speech", "log", KeyChords.Log, () =>
        {
            if (!_settingsActive) OnLogToggleClick(LogToggleButton, new RoutedEventArgs());
        });
        ToolTipService.SetToolTip(AddButton, KeyboardMap.Hint("添加音频或视频文件", KeyChords.Open));
        _ready = true;
        PendingSaves.Register(FlushParamsAsync);
        UpdateAvailability();
        UpdateSummary();
        ApplyLogPresentation();
    }

    // ---- lifecycle -------------------------------------------------------------------------
    private async void OnLoaded(object sender, RoutedEventArgs args) => await RefreshSpeechAsync();

    private async Task RefreshSpeechAsync()
    {
        if (App.Bridge is null || App.BridgeBootstrap is null)
        {
            Say("没有连接到后台服务。请通过 main.py --frontend winui 启动本界面。", InfoBarSeverity.Error);
            return;
        }
        App.Bridge.Disconnected -= OnDisconnected;
        App.Bridge.Disconnected += OnDisconnected;
        App.Bridge.EventReceived -= OnHostEvent;
        App.Bridge.EventReceived += OnHostEvent;
        await RunAsync(async () =>
        {
            var boot = await App.BridgeBootstrap;
            if (!_loadedOnce)
            {
                _loadedOnce = true;
                LoadParams(boot.Obj("domains").Obj("speech").Obj("params"));
            }
            else
            {
                // Coming back to this page must not throw away parameter edits that were not saved yet: reload from the host only when
                // nothing differs from what the host last reported (and nothing is running).
                var unsaved = CollectChanges().Count;
                if (ParamRules.ShouldReload(unsaved > 0, _running)) LoadParams(await App.Bridge.RequestAsync("speech.get_params", new { }));
                else if (unsaved > 0) ScheduleParamSave();      // a change that was still waiting to be written when the page was left
            }
            // Always fresh: the queue can change while this page is not shown (for example a download
            // handing its media over), so the bootstrap snapshot is only ever the first guess.
            ApplySnapshot(await App.Bridge.RequestAsync("speech.state", new { }));
        });
    }

    private void OnDisconnected(string reason) => DispatcherQueue.TryEnqueue(() =>
    {
        Say(reason, InfoBarSeverity.Error);
        UpdateAvailability();
    });

    private void OnHostEvent(JsonElement message)
    {
        // speech.handoff is not handled here: the shell (MainWindow, NoticeHost) tells the user about a hand-off, whichever page is showing.
        if (message.GetProperty("event").GetString() != "speech.changed") return;
        var payload = message.GetProperty("payload").Clone();
        DispatcherQueue.TryEnqueue(() => ApplySnapshot(payload));
    }

    // ---- snapshots -------------------------------------------------------------------------
    /// <summary>
    /// Brings a list in line with the host's rows without rebuilding it: rows that stay are updated in place, vanished ones removed, new
    /// ones inserted, moved ones moved. A watched folder adds files all the time; a rebuild would reset the scroll position and the selection.
    /// </summary>
    private void Sync(IReadOnlyList<JsonElement> rows, ObservableCollection<SpeechQueueItem> items)
    {
        var wanted = rows.Select(row => row.Str("item_id")).ToList();
        var wantedSet = new HashSet<string>(wanted);
        var before = _suppress;
        _suppress = true;
        try
        {
            for (var i = items.Count - 1; i >= 0; i--)
                if (!wantedSet.Contains(items[i].Id)) items.RemoveAt(i);
            for (var i = 0; i < rows.Count; i++)
            {
                if (i < items.Count && items[i].Id == wanted[i]) { items[i].Update(rows[i]); continue; }
                var at = -1;
                for (var j = i + 1; j < items.Count && at < 0; j++)
                    if (items[j].Id == wanted[i]) at = j;
                if (at >= 0) { items.Move(at, i); items[i].Update(rows[i]); }
                else items.Insert(i, SpeechQueueItem.From(rows[i]));
            }
        }
        finally { _suppress = before; }
    }

    private void ApplySnapshot(JsonElement snapshot)
    {
        if (snapshot.ValueKind != JsonValueKind.Object) return;
        var rows = snapshot.Items("items");
        Sync(rows.Where(row => row.Str("kind", "transcribe") == "transcribe").ToList(), _items);
        Sync(rows.Where(row => row.Str("kind") is "align" or "direct").ToList(), _pairItems);
        _textSources.Clear();
        foreach (var row in rows.Where(row => row.Str("kind") is "align" or "direct"))
            _textSources[row.Str("item_id")] = row.Str("text_label", "已有 SRT");
        if (_logItemOverride is not null && !rows.Any(row => row.Str("item_id") == _logItemOverride.Id)) _logItemOverride = null;
        UpdateEmptyStates();
        QueueHead.Text = _items.Count == 0 ? "文件" : $"文件（{_items.Count}）";
        PairHead.Text = _pairItems.Count == 0 ? "文本与视频" : $"文本与视频（{_pairItems.Count}）";
        QueuePaneToggle.Content = $"文件（{_items.Count}）";
        PairPaneToggle.Content = $"配对（{_pairItems.Count}）";
        var wasRunning = _running;
        _running = snapshot.Bool("running");
        _stopping = snapshot.Str("phase") == "stopping";
        var counts = snapshot.Obj("counts");
        var overall = snapshot.Obj("progress_overall");
        // The host's overall progress (finished of all, a running item by its own percent); an older host gives none and the bar moves per item.
        _overallPercent = overall.TryGet("percent", out var percent) && percent.ValueKind == JsonValueKind.Number ? percent.GetDouble() : null;
        if (!overall.TryGet("total", out _) && rows.Count > 0)
            _overallPercent = Math.Min(100.0, 100.0 * (counts.Int("done") + counts.Int("failed") + counts.Int("stopped")) / rows.Count);
        var summary = snapshot.Str("summary");
        _hostSummary = _running
            ? QueueText.RunSummary(_stopping, snapshot.Str("mode") == "align", (int)counts.Int("done"), (int)(counts.Int("running") + counts.Int("preflight")),
                (int)counts.Int("waiting"), (int)counts.Int("failed"))
            : summary.Length > 0 ? summary : rows.Count == 0 ? string.Empty : $"共 {rows.Count} 个项目，尚未开始。";
        ApplyMonitor(snapshot.Obj("monitor"));
        ApplyLog(snapshot);
        _lastRevision = snapshot.Int("revision", -1);
        if (wasRunning && !_running)
        {
            var failed = counts.Int("failed");
            Say(_hostSummary, failed > 0 ? InfoBarSeverity.Warning : InfoBarSeverity.Success);
        }
        UpdateDetail();
        UpdateAvailability();
    }

    /// <summary>
    /// An empty list turns the whole workspace into the drop target (as in Qt): the split view with its pane, detail and log is hidden,
    /// not just covered, so no empty list or log shows through. A log that already has lines (text jobs) keeps the video view reachable.
    /// </summary>
    private void UpdateEmptyStates()
    {
        var emptyQueue = _items.Count == 0 && _log.Count == 0 && _logItemOverride is null;
        EmptyQueue.Visibility = emptyQueue ? Visibility.Visible : Visibility.Collapsed;
        QueueSplit.Visibility = emptyQueue ? Visibility.Collapsed : Visibility.Visible;
        var emptyPairs = _pairItems.Count == 0;
        EmptyAlign.Visibility = emptyPairs ? Visibility.Visible : Visibility.Collapsed;
        AlignSplit.Visibility = emptyPairs ? Visibility.Collapsed : Visibility.Visible;
    }

    // ---- layout: both business views use a left file pane, overlaid below 760 px -------------------
    private void OnPageSizeChanged(object sender, SizeChangedEventArgs e)
    {
        var margin = (Thickness)Application.Current.Resources["VrfPageMargin"];
        var width = e.NewSize.Width - margin.Left - margin.Right;
        var inline = width >= FilePaneInlineWidth;
        var changed = inline != _filePaneInline;
        _filePaneInline = inline;
        foreach (var split in new[] { QueueSplit, AlignSplit })
        {
            split.DisplayMode = inline ? SplitViewDisplayMode.Inline : SplitViewDisplayMode.Overlay;
            split.OpenPaneLength = inline ? 260 : Math.Max(220, Math.Min(300, width - 48));
            split.PaneBackground = inline ? null : ThemeBrush("VrfAppBackgroundBrush");
            if (changed || inline) split.IsPaneOpen = inline;
        }
        QueuePaneBorder.Background = AlignPaneBorder.Background = inline ? null : ThemeBrush("VrfSurfaceBrush");
        QueuePaneToggle.Visibility = PairPaneToggle.Visibility = inline ? Visibility.Collapsed : Visibility.Visible;
    }

    private Brush ThemeBrush(string key) =>
        TokenRegistry.Get(key, Root.ActualTheme == ElementTheme.Dark ? "Dark" : "Light") ?? (Brush)Application.Current.Resources[key];

    private void OnQueuePaneToggleClick(object sender, RoutedEventArgs e) => QueueSplit.IsPaneOpen = !QueueSplit.IsPaneOpen;
    private void OnPairPaneToggleClick(object sender, RoutedEventArgs e) => AlignSplit.IsPaneOpen = !AlignSplit.IsPaneOpen;
    private void OnQueuePaneClosed(SplitView sender, object args) { if (!_filePaneInline) QueuePaneToggle.Focus(FocusState.Programmatic); }
    private void OnAlignPaneClosed(SplitView sender, object args) { if (!_filePaneInline) PairPaneToggle.Focus(FocusState.Programmatic); }
    private void OnQueueItemClick(object sender, ItemClickEventArgs e) { if (!_filePaneInline) QueueSplit.IsPaneOpen = false; }
    private void OnAlignItemClick(object sender, ItemClickEventArgs e) { if (!_filePaneInline) AlignSplit.IsPaneOpen = false; }

    private void OnTabChanged()
    {
        var pairs = Tabs.SelectedIndex == 1;
        AddButton.Visibility = QueueOutputOptions.Visibility = RetryTimingButton.Visibility = pairs ? Visibility.Collapsed : Visibility.Visible;
        AddPairButton.Visibility = AlignOutputOptions.Visibility = DirectOutputButton.Visibility = pairs ? Visibility.Visible : Visibility.Collapsed;
        if (!_filePaneInline) QueueSplit.IsPaneOpen = AlignSplit.IsPaneOpen = false;
        UpdateLogScopeFromSelection();
        UpdateAvailability();
    }

    // ---- adding media ----------------------------------------------------------------------
    private async void OnAddClick(object sender, RoutedEventArgs e)
    {
        IReadOnlyList<string> paths;
        try { paths = await HostUi.PickFilesAsync(MediaExtensions); }
        catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
        if (paths.Count > 0) await AddAsync(paths);
    }

    private void OnDragEnter(object sender, DragEventArgs e)
    {
        if (e.DataView.Contains(StandardDataFormats.StorageItems) && _items.Count == 0 && Tabs.SelectedIndex == 0) EmptyQueue.IsDropHighlighted = true;
    }

    private void OnDragOver(object sender, DragEventArgs e)
    {
        if (e.DataView.Contains(StandardDataFormats.StorageItems))
        {
            e.AcceptedOperation = DataPackageOperation.Copy;
            e.DragUIOverride.Caption = "添加音频/视频";
        }
    }

    private void OnDragLeave(object sender, DragEventArgs e) => EmptyQueue.IsDropHighlighted = false;

    private async void OnDrop(object sender, DragEventArgs e)
    {
        var deferral = e.GetDeferral();
        EmptyQueue.IsDropHighlighted = false;
        try
        {
            var items = await e.DataView.GetStorageItemsAsync();
            var paths = items.Select(item => item.Path)
                .Where(path => MediaExtensions.Contains(System.IO.Path.GetExtension(path), StringComparer.OrdinalIgnoreCase)).ToList();
            if (paths.Count == 0) Say("只能添加音频或视频文件（wav、mp3、m4a、flac、ogg、aac、webm、mp4、mkv、mov）。", InfoBarSeverity.Warning);
            else
            {
                Tabs.SelectedIndex = 0;   // dropped on another sub-page: show where the files went
                await AddAsync(paths);
            }
        }
        catch (Exception ex) { Say($"无法读取拖入的文件：{ex.Message}", InfoBarSeverity.Error); }
        finally { deferral.Complete(); }
    }

    private async Task AddAsync(IReadOnlyList<string> paths) => await RunAsync(async () =>
    {
        var result = await App.Bridge!.RequestAsync("speech.add_files", new { paths }, mutation: true, timeout: TimeSpan.FromSeconds(30));
        ApplySnapshot(result.Obj("snapshot"));
        ReportAdded(result);
    });

    private void ReportAdded(JsonElement result)
    {
        var added = result.Items("added").Count;
        var skipped = result.Items("skipped");
        if (skipped.Count > 0)
        {
            var detail = string.Join("；", skipped.Take(3).Select(item => $"{System.IO.Path.GetFileName(item.Str("path"))}：{item.Str("message")}"));
            Say($"已添加 {added} 个文件，{skipped.Count} 个未添加。{detail}", added == 0 ? InfoBarSeverity.Warning : InfoBarSeverity.Informational);
        }
        else Say($"已添加 {added} 个文件。", InfoBarSeverity.Success);
    }

    // ---- queue commands --------------------------------------------------------------------
    private IReadOnlyList<SpeechQueueItem> Selected => QueueList.SelectedItems.OfType<SpeechQueueItem>().ToList();
    private IReadOnlyList<SpeechQueueItem> SelectedPairs => AlignList.SelectedItems.OfType<SpeechQueueItem>().ToList();
    private IReadOnlyList<SpeechQueueItem> DetailSelection => _logItemOverride is { } item ? new[] { item } : Selected;

    private static bool Startable(SpeechQueueItem item) => item.State is "waiting" or "failed" or "stopped";

    private async void OnStartClick(object sender, RoutedEventArgs e)
    {
        if (Tabs.SelectedIndex == 1) { await StartPairsAsync(); return; }
        var ids = Selected.Where(item => !item.Active).Select(item => item.Id).ToList();
        await RunAsync(async () =>
        {
            if (!await SaveParamsAsync(false)) return;
            var result = await App.Bridge!.RequestAsync("speech.start",
                HostUi.Args(("item_ids", ids.Count > 0 ? ids : null), ("audio_track", AudioTrack)),
                mutation: true, timeout: TimeSpan.FromSeconds(60));
            ApplySnapshot(result.Obj("snapshot"));
            Say("已开始转录。模型与运行时检查在后台进行，缺少组件会在对应项目上提示。", InfoBarSeverity.Informational);
        });
    }

    private async void OnRetryTimingClick(object sender, RoutedEventArgs e)
    {
        var ids = Selected.Where(item => item.CanRetryTiming).Select(item => item.Id).ToList();
        if (ids.Count == 0 || ids.Count != Selected.Count)
        {
            Say("请只选择“Qwen 识别完成、生成字幕时间失败”的项目：它们的识别结果会被复用，不必重新识别。", InfoBarSeverity.Warning);
            return;
        }
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("speech.retry_timing", new { item_ids = ids }, mutation: true, timeout: TimeSpan.FromSeconds(60));
            ApplySnapshot(result.Obj("snapshot"));
            Say("已开始重试字幕时间，复用本次会话已识别的完整文本。", InfoBarSeverity.Informational);
        });
    }

    /// <summary>
    /// "Stop comes before everything else": this click never waits behind the page's busy gate (a pending save or add would
    /// otherwise swallow it). The page first shows "stopping" locally so a second click cannot double-send, then asks the
    /// host; if the request fails the local state is rolled back and the reason is shown.
    /// </summary>
    private async void OnStopClick(object sender, RoutedEventArgs e)
    {
        if (!_running || _stopping || App.Bridge?.IsConnected != true) return;
        _stopping = true;
        var summaryBefore = _hostSummary;
        _hostSummary = QueueText.RunSummary(true, false, 0, 0, 0, 0);
        UpdateAvailability();
        var stopped = await PageKit.RunImmediate(async () =>
        {
            var result = await App.Bridge!.RequestAsync("speech.stop", new { }, mutation: true);
            ApplySnapshot(result.Obj("snapshot"));
        }, message => Say(message, InfoBarSeverity.Error), "停止未完成");
        if (!stopped)
        {
            // The host never confirmed: undo the local "stopping" state (a later snapshot corrects the text if it moved on).
            _stopping = false;
            _hostSummary = summaryBefore;
            UpdateAvailability();
        }
    }

    private async void OnImportSplitClick(SplitButton sender, SplitButtonClickEventArgs args) => await ImportAsync(false, DetailSelection);
    private async void OnImportClick(object sender, RoutedEventArgs e) => await ImportAsync(false, DetailSelection);
    private async void OnImportAndTranslateClick(object sender, RoutedEventArgs e) => await ImportAsync(true, DetailSelection);
    private async void OnImportPairClick(object sender, RoutedEventArgs e) => await ImportAsync(false, SelectedPairs);

    private async Task ImportAsync(bool start, IReadOnlyList<SpeechQueueItem> from)
    {
        var item = from.FirstOrDefault(entry => entry.CanImport);
        if (item is null) { Say("请先选中一个已生成 SRT 的项目。", InfoBarSeverity.Warning); return; }
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("speech.import_subtitle", new { item_id = item.Id, start }, mutation: true, timeout: TimeSpan.FromSeconds(60));
            ApplySnapshot(result.Obj("snapshot"));
            Say(result.Str("message"), result.Bool("imported") ? InfoBarSeverity.Success : InfoBarSeverity.Warning);
        });
    }

    private void OnRevealClick(object sender, RoutedEventArgs e)
    {
        var item = DetailSelection.FirstOrDefault();
        if (item is null) return;
        var error = HostUi.Reveal(item.OutputPath.Length > 0 ? item.OutputPath : item.Path);
        if (error is not null) Say(error, InfoBarSeverity.Warning);
    }

    private void OnCopyPathClick(object sender, RoutedEventArgs e)
    {
        var paths = Selected.Select(item => item.Path).Where(path => path.Length > 0).ToList();
        if (paths.Count == 0) return;
        var package = new DataPackage();
        package.SetText(string.Join(Environment.NewLine, paths));
        Clipboard.SetContent(package);
        Say(paths.Count == 1 ? "已复制完整路径。" : $"已复制 {paths.Count} 个路径。", InfoBarSeverity.Success);
    }

    private async void OnRemoveClick(object sender, RoutedEventArgs e) => await RemoveAsync(Selected);
    private async void OnRemovePairClick(object sender, RoutedEventArgs e) => await RemoveAsync(SelectedPairs);

    private async Task RemoveAsync(IReadOnlyList<SpeechQueueItem> from)
    {
        var ids = from.Where(item => !item.Active).Select(item => item.Id).ToList();
        if (ids.Count == 0) return;
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("speech.remove", new { item_ids = ids }, mutation: true);
            ApplySnapshot(result.Obj("snapshot"));
        });
    }

    private async void OnClearFinishedClick(object sender, RoutedEventArgs e) => await RunAsync(async () =>
    {
        var result = await App.Bridge!.RequestAsync("speech.clear", new { scope = "finished" }, mutation: true);
        ApplySnapshot(result.Obj("snapshot"));
    });

    private void OnQueueKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key == VirtualKey.Delete && Selected.Any(item => !item.Active))
        {
            e.Handled = true;
            _ = RemoveAsync(Selected);
        }
    }

    /// <summary>The row that was hit becomes the selection when it was not part of it, so the menu acts on what was clicked.</summary>
    private void OnQueueContextRequested(UIElement sender, ContextRequestedEventArgs e)
    {
        for (var node = e.OriginalSource as DependencyObject; node is not null; node = VisualTreeHelper.GetParent(node))
        {
            if (node is not ListViewItem { Content: SpeechQueueItem hit }) continue;
            if (!QueueList.SelectedItems.Contains(hit))
            {
                QueueList.SelectedItems.Clear();
                QueueList.SelectedItems.Add(hit);
            }
            break;
        }
    }

    private void OnQueueMenuOpening(object sender, object e)
    {
        var chosen = Selected;
        var free = App.Bridge?.IsConnected == true && !_busy;
        MenuCopyPath.IsEnabled = chosen.Count > 0;
        MenuReveal.IsEnabled = chosen.Count > 0;
        MenuImport.IsEnabled = free && chosen.Any(item => item.CanImport);
        MenuImportStart.IsEnabled = MenuImport.IsEnabled;
        MenuRetryTiming.IsEnabled = free && !_running && chosen.Count > 0 && chosen.All(item => item.CanRetryTiming);
        MenuRemove.IsEnabled = free && chosen.Any(item => !item.Active);
    }

    private void OnSelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppress) return;
        _logItemOverride = null;
        UpdateDetail();
        UpdateAvailability();
        UpdateLogScopeFromSelection();
    }

    // ---- the item panel --------------------------------------------------------------------
    private void UpdateDetail()
    {
        var chosen = DetailSelection;
        DetailBadge.Visibility = Visibility.Collapsed;
        DetailActions.Visibility = Visibility.Collapsed;
        if (chosen.Count == 0)
        {
            DetailTitle.Text = "全部文件";
            DetailText.Text = _items.Count == 0 ? string.Empty : $"{_items.Count} 个文件；未选中文件时转录全部待处理文件。";
        }
        else if (chosen.Count > 1)
        {
            DetailTitle.Text = $"已选 {chosen.Count} 个文件";
            DetailText.Text = "开始转录时只处理选中的文件；右键可以复制路径或从列表移除。";
        }
        else
        {
            var item = chosen[0];
            DetailTitle.Text = item.Name;
            DetailBadge.Kind = item.BadgeKind;
            DetailBadge.Text = item.BadgeText;
            DetailBadge.Visibility = Visibility.Visible;
            var lines = new List<string> { item.Path };
            if (item.OutputPath.Length > 0) lines.Add("输出：" + item.OutputPath);
            if (item.State == "failed" && item.FailureReason.Length > 0) lines.Add(item.FailureReason);
            else if (item.Subline.Length > 0 && item.Active) lines.Add(item.Subline);
            DetailText.Text = string.Join("\n", lines);
            DetailActions.Visibility = Visibility.Visible;
            ImportButton.Visibility = item.CanImport ? Visibility.Visible : Visibility.Collapsed;
        }
        UpdatePairDetail();
    }

    // ---- shared plumbing -------------------------------------------------------------------
    private async Task RunAsync(Func<Task> operation)
    {
        if (_busy) return;
        _busy = true;
        UpdateAvailability();
        try { await operation(); }
        catch (Exception ex) { Say($"操作未完成：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
        finally { _busy = false; UpdateAvailability(); }
    }

    private async Task RunAsync(Func<Task<bool>> operation) => await RunAsync(async () => { await operation(); });

    /// <summary>A short result for the user, in the shell's notice stack (it does not push the page). Messages that point at the component page get its button.</summary>
    private static void Say(string message, InfoBarSeverity severity)
    {
        if (message.Length == 0) return;
        PageKit.NotifyWithComponents("speech.status", message, severity);
    }

    private void UpdateStatusBar()
    {
        var connected = App.Bridge?.IsConnected == true;
        StatusBar.Summary = !connected ? "没有连接到后台服务，无法转录。" : _hostSummary;
        StatusBar.Detail = Tabs.SelectedIndex == 1 ? string.Empty : ParamSummaryText.Text;
        StatusBar.ProgressVisible = _running;
        StatusBar.IsIndeterminate = _running && (_overallPercent is null || _stopping);
        StatusBar.ProgressValue = _overallPercent ?? 0;
        StatusBar.IsPaused = _stopping;
        StatusBar.IsError = false;
    }

    private void UpdateAvailability()
    {
        var connected = App.Bridge?.IsConnected == true;
        var free = connected && !_busy;
        var selected = Selected;
        var pairs = SelectedPairs;
        var pairsTab = Tabs.SelectedIndex == 1;
        AddButton.IsEnabled = free;
        // The one primary action: start, with its scope in the words; the stop button takes its place while a run is active.
        var startable = (pairsTab ? _pairItems.Where(item => item.Kind == "align") : _items).Count(Startable);
        var selectedStartable = (pairsTab ? pairs.Where(item => item.Kind == "align") : selected).Count(item => !item.Active);
        StartText.Text = QueueText.SpeechStart(selectedStartable, startable, pairsTab);
        AutomationPropertiesName(StartButton, StartText.Text);
        StartButton.Visibility = _running ? Visibility.Collapsed : Visibility.Visible;
        StopButton.Visibility = _running ? Visibility.Visible : Visibility.Collapsed;
        StartButton.IsEnabled = free && !_running && (pairsTab ? _pairItems.Any(item => item.Kind == "align") : _items.Count > 0);
        StopButton.IsEnabled = connected && _running && !_stopping;
        StopText.Text = _stopping ? "正在停止…" : "停止";
        // item panel and row menu
        ImportButton.IsEnabled = free && DetailSelection.Any(item => item.CanImport);
        RevealButton.IsEnabled = selected.Count > 0 || _logItemOverride is not null;
        RetryTimingButton.IsEnabled = free && !_running && selected.Count > 0 && selected.All(item => item.CanRetryTiming);
        PreflightButton.IsEnabled = free && !_running;
        RemoveButton.IsEnabled = free && selected.Any(item => !item.Active);
        ClearButton.IsEnabled = free;
        SelectionText.Text = selected.Count > 0 ? $"已选 {selected.Count} 项" : string.Empty;
        SelectionText.Visibility = selected.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
        QueueBatchBar.Visibility = selected.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
        // parameters: one container is enabled or not, so nothing nested can be missed while a run is active
        var editable = !_running && !_busy;
        ParamBody.IsEnabled = editable || _settingsRoute == "speech-monitor";
        OutputBox.IsEnabled = editable;
        PickOutputButton.IsEnabled = editable;
        AutoTranslateSwitch.IsEnabled = editable;
        _form.SetEnabled(editable);
        ResetAdvancedButton.IsEnabled = free && editable;
        // text alignment
        AddPairButton.IsEnabled = free && editable;
        DirectOutputButton.IsEnabled = free && editable;
        ImportPairButton.IsEnabled = free && pairs.Any(item => item.CanImport);
        ImportPairButton.Visibility = pairs.Any(item => item.CanImport) ? Visibility.Visible : Visibility.Collapsed;
        RemovePairButton.IsEnabled = free && pairs.Any(item => !item.Active);
        RemovePairButton.Visibility = pairs.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
        AlignTrackBox.IsEnabled = editable;
        AlignOutputBox.IsEnabled = editable;
        PickAlignOutputButton.IsEnabled = editable;
        UpdateMonitorAvailability(connected);
        UpdateStatusBar();
    }

    private static void AutomationPropertiesName(DependencyObject element, string name) =>
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(element, name);
}
