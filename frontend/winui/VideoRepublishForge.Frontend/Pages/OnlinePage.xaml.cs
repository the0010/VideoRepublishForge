using System.Collections.ObjectModel;
using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.Storage.Streams;
using Windows.System;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Online-video workflow. Parsing, the download queue, pause/stop/cancel semantics, resume after a
/// restart and the Cookie state are the host's; this page renders its snapshots and sends commands.
/// Lifecycle, snapshots and commands live here; layout / dialogs, the download queue and settings use the matching partial files.
/// </summary>
public sealed partial class OnlinePage : Page
{
    private readonly ObservableCollection<OnlineResultItem> _results = new();
    private readonly ObservableCollection<OnlineTaskItem> _tasks = new();
    private readonly ObservableCollection<PartialEntry> _partials = new();
    private readonly Dictionary<string, JsonElement> _details = new();
    private string? _detailsFor;
    private string _defaultOutput = string.Empty;
    private bool _busy;
    private bool _available = true;
    private bool _parsing;
    private bool _suppress;
    private bool _optionsLoaded;
    private bool _queueBeside;
    private int _partialsPrior = -1;
    private int _estimateSequence;
    private int _thumbnailSequence;
    private bool _selectionOk;
    private readonly HashSet<string> _muxedVideos = new();
    private int _parseDone;
    private int _parseTotal;

    /// <summary>Sub-navigation (SelectorBar) and the panel it shows.</summary>
    private TabSwitcher Tabs = null!;

    public OnlinePage()
    {
        InitializeComponent();
        Tabs = new TabSwitcher(TabBar, new UIElement[] { TabParse, TabQueue });
        Tabs.Changed += _ => ArrangeDetailsQueue();
        InitializeWorkspace();
        NavigationCacheMode = Microsoft.UI.Xaml.Navigation.NavigationCacheMode.Required;
        ResultList.ItemsSource = _results;
        TaskList.ItemsSource = _tasks;
        PartialsList.ItemsSource = _partials;
        AuthSourceBox.ItemsSource = AuthSources.Select(item => new ChoiceItem(item.Value, item.Label)).ToList();
        StateFilterBox.ItemsSource = StateFilters.Select(item => new ChoiceItem(item.Value, item.Label)).ToList();
        StateFilterBox.SelectedIndex = 0;
        SortBox.ItemsSource = SortModes.Select(item => new ChoiceItem(item.Value, item.Label)).ToList();
        SortBox.SelectedIndex = 0;
        MoreButton.Flyout = TaskMenu;
        _searchTimer.Tick += async (_, _) =>
        {
            _searchTimer.Stop();
            await ApplyTaskViewAsync();
        };
        Loaded += OnLoaded;
        Unloaded += (_, _) =>
        {
            _searchTimer.Stop();
            _sourceDrawerOpen = _filterDrawerOpen = false;
            if (App.Bridge is null) return;
            App.Bridge.Disconnected -= OnDisconnected;
            App.Bridge.EventReceived -= OnHostEvent;
        };
        // Shortcuts of this page: Ctrl+L puts the cursor in the link box, Ctrl+F in the queue's search box; Ctrl+Enter in the link box parses.
        KeyboardMap.Bind(this, "online", "focus-link", KeyChords.FocusLink, FocusLinks);
        KeyboardMap.Bind(this, "online", "find", KeyChords.Find, FocusQueueSearch);
        ToolTipService.SetToolTip(UrlBox, KeyboardMap.Hint("每行一个链接", KeyChords.Submit) + " 解析");
        _ready = true;
        UpdateAvailability();
    }

    // ---- lifecycle -------------------------------------------------------------------------
    private async void OnLoaded(object sender, RoutedEventArgs args)
    {
        if (!_showingSettings) ApplyWorkspaceLayout(WorkspaceGrid.ActualWidth);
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
            await App.BridgeBootstrap;
            ApplySnapshot(await App.Bridge.RequestAsync("online.state", new { }));
        });
    }

    private void OnDisconnected(string reason) => DispatcherQueue.TryEnqueue(() =>
    {
        Say(reason, InfoBarSeverity.Error);
        UpdateAvailability();
    });

    private void OnHostEvent(JsonElement message)
    {
        var name = message.GetProperty("event").GetString();
        // online.notice is not handled here: the shell (MainWindow, NoticeHost) tells the user about a hand-off, whichever page is showing.
        if (name is not ("online.changed" or "online.thumbnail_ready")) return;
        var payload = message.GetProperty("payload").Clone();
        DispatcherQueue.TryEnqueue(() =>
        {
            if (name == "online.changed") ApplySnapshot(payload, fromEvent: true);
            else _ = ShowThumbnailDataAsync(payload.Str("result_id"), payload.Str("data"));
        });
    }

    /// <summary>A short result for the user, in the shell's notice stack (it does not push the page).</summary>
    private static void Say(string message, InfoBarSeverity severity)
    {
        if (message.Length == 0) return;
        PageKit.NotifyWithComponents("online.status", message, severity);
    }

    // ---- snapshots -------------------------------------------------------------------------
    private void ApplySnapshot(JsonElement snapshot, bool fromEvent = false)
    {
        if (snapshot.ValueKind != JsonValueKind.Object) return;
        var wasAvailable = _available;
        _available = snapshot.Bool("available", true);
        _parsing = snapshot.Bool("parsing");
        UnavailableState.Hint = snapshot.Str("unavailable_reason");
        if (!_available && wasAvailable) Say(snapshot.Str("unavailable_reason"), InfoBarSeverity.Error);

        SyncResults(snapshot.Items("results"));
        ApplyParseProgress(snapshot.Obj("parse_progress"));
        ApplyTasks(snapshot, fromEvent);

        var notice = snapshot.Str("notice");
        if (notice.Length > 0 && notice != _lastNotice) Say(notice, InfoBarSeverity.Informational);
        _lastNotice = notice;
        var persistence = snapshot.Str("persistence_notice");
        if (persistence.Length > 0 && persistence != _lastPersistence) Say(persistence, InfoBarSeverity.Warning);
        _lastPersistence = persistence;

        _defaultOutput = snapshot.Str("output_dir", _defaultOutput);
        ApplyAuth(snapshot.Obj("auth"));
        if (!_optionsLoaded)
        {
            _optionsLoaded = true;
            ShowOptions(snapshot.Obj("options"));
        }
        PotStatus.Text = PotStatusText(snapshot.Obj("auth"), snapshot.Obj("options"));
        ApplyPartials(snapshot.Obj("partials"));
        UpdateAvailability();
    }

    private string _lastNotice = string.Empty;
    private string _lastPersistence = string.Empty;

    // ---- retained download caches (O09 / O10) ---------------------------------------------------
    private void ApplyPartials(JsonElement partials)
    {
        if (partials.ValueKind != JsonValueKind.Object) return;
        var count = (int)partials.Int("count");
        PartialsExpander.Visibility = count > 0 ? Visibility.Visible : Visibility.Collapsed;
        PartialsExpander.Header = $"上次有 {count} 项未完成的下载";
        PartialsText.Text = partials.Str("text");
        var prior = (int)partials.Int("prior_count");
        if (prior != _partialsPrior)
        {
            _partialsPrior = prior;
            _ = RefreshPartialsAsync();
        }
    }

    private async Task RefreshPartialsAsync()
    {
        try
        {
            var listing = await App.Bridge!.RequestAsync("online.partials", new { });
            _partials.Clear();
            foreach (var entry in listing.Items("entries"))
                _partials.Add(new PartialEntry($"{entry.Str("title")} · {entry.Str("size")}", entry.Str("source_url"), FillUrl));
        }
        catch (Exception) { /* the summary line above still tells the count */ }
    }

    /// <summary>Puts a link of an unfinished download into the link box (after the links already there), so parsing it again resumes the download.</summary>
    private void FillUrl(string url)
    {
        var present = UrlBox.Text.Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
        if (!present.Contains(url)) UrlBox.Text = present.Length == 0 ? url : string.Join("\n", present.Append(url));
        FocusLinks();
        Say("已填入上次未完成下载的链接。点击“解析”后重新添加，即可尝试断点续传。", InfoBarSeverity.Informational);
    }

    private async void OnRefreshPartialsClick(object sender, RoutedEventArgs e) => await RefreshPartialsAsync();

    private void OnOpenComponentsClick(object sender, RoutedEventArgs e) => App.MainWindow?.NavigateTo("components");
    private void OnGoParseClick(object sender, RoutedEventArgs e) => FocusLinks();

    // ---- parse & add -----------------------------------------------------------------------
    private async void OnParseClick(object sender, RoutedEventArgs e)
    {
        if (_parsing) { await CancelParseAsync(); return; }
        await ParseAsync();
    }

    private async void OnUrlKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key != VirtualKey.Enter) return;
        var ctrl = Microsoft.UI.Input.InputKeyboardSource.GetKeyStateForCurrentThread(VirtualKey.Control).HasFlag(Windows.UI.Core.CoreVirtualKeyStates.Down);
        if (!ctrl) return;
        e.Handled = true;
        if (!_parsing) await ParseAsync();
    }

    private void OnUrlTextChanged(object sender, TextChangedEventArgs e) => UpdateAvailability();

    private async Task ParseAsync()
    {
        var urls = UrlBox.Text.Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToList();
        if (urls.Count == 0) { Say("请粘贴一个或多个视频链接，每行一个。", InfoBarSeverity.Warning); return; }
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("online.parse", new { urls, use_cookies = true }, mutation: true);
            ApplySnapshot(result.Obj("snapshot"));
        });
    }

    /// <summary>Cancelling a parse interrupts: it never waits behind the page's busy gate.</summary>
    private async Task CancelParseAsync()
    {
        await PageKit.RunImmediate(async () =>
            ApplySnapshot((await App.Bridge!.RequestAsync("online.cancel_parse", new { }, mutation: true)).Obj("snapshot")),
            message => Say(message, InfoBarSeverity.Error), "取消解析未完成");
    }

    private void ApplyParseProgress(JsonElement progress)
    {
        if (progress.TryGet("total", out _))
        {
            _parseTotal = (int)progress.Int("total");
            _parseDone = (int)progress.Int("done");
        }
        else
        {
            // An older host sends no batch progress: the result rows tell it.
            _parseTotal = _results.Count(item => item.State is "waiting" or "parsing" or "success" or "failed" or "cancelled");
            _parseDone = _results.Count(item => item.State is "success" or "failed" or "cancelled");
            if (!_parsing) _parseTotal = _parseDone = 0;
        }
    }

    private async void OnRemoveResultClick(object sender, RoutedEventArgs e) => await RemoveSelectedResultAsync();

    private async void OnResultKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key != VirtualKey.Delete) return;
        e.Handled = true;
        await RemoveSelectedResultAsync();
    }

    private async Task RemoveSelectedResultAsync()
    {
        if (ResultList.SelectedItem is not OnlineResultItem { State: not ("waiting" or "parsing") } item) return;
        await RunAsync(async () =>
        {
            _details.Remove(item.Id);
            if (_detailsFor == item.Id) _detailsFor = null;
            ApplySnapshot((await App.Bridge!.RequestAsync("online.remove_result", new { result_id = item.Id }, mutation: true)).Obj("snapshot"));
        });
    }

    // ---- recovery of a failed link (C-H04) -------------------------------------------------------------
    private async void OnRecoverNoCookieClick(object sender, RoutedEventArgs e)
    {
        if (ResultList.SelectedItem is not OnlineResultItem { Failed: true } item) return;
        await RunAsync(async () =>
        {
            // The host parses the same link again without cookies and replaces the failed row.
            var result = await App.Bridge!.RequestAsync("online.parse", new { result_id = item.Id, use_cookies = false }, mutation: true);
            ApplySnapshot(result.Obj("snapshot"));
            Say("正在不使用 Cookie 重新解析这个链接。", InfoBarSeverity.Informational);
        });
    }

    private async void OnRecoverReparseClick(object sender, RoutedEventArgs e)
    {
        if (ResultList.SelectedItem is not OnlineResultItem { Failed: true } item) return;
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("online.parse", new { result_id = item.Id, use_cookies = true }, mutation: true);
            ApplySnapshot(result.Obj("snapshot"));
        });
    }

    private void SyncResults(IReadOnlyList<JsonElement> rows)
    {
        var selected = (ResultList.SelectedItem as OnlineResultItem)?.Id;
        var ids = rows.Select(row => row.Str("result_id")).ToList();
        if (_results.Select(item => item.Id).SequenceEqual(ids))
        {
            for (var i = 0; i < rows.Count; i++) _results[i].Update(rows[i]);
        }
        else
        {
            _suppress = true;
            _results.Clear();
            foreach (var row in rows) _results.Add(OnlineResultItem.From(row));
            ResultList.SelectedItem = _results.FirstOrDefault(item => item.Id == selected);
            _suppress = false;
        }
        EmptyResults.Visibility = _results.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        ResultsHead.Text = QueueText.ResultsHead(_results.Count);
        SourceToggle.Content = $"链接与结果（{_results.Count}）";
        if (ResultList.SelectedItem is null && _results.Count > 0)
        {
            var firstSuccess = _results.LastOrDefault(item => item.Success);
            if (firstSuccess is not null && _detailsFor is null) ResultList.SelectedItem = firstSuccess;
            else ShowChosen();
        }
        else if (ResultList.SelectedItem is OnlineResultItem current && current.Success && _detailsFor != current.Id)
        {
            _ = LoadDetailsAsync(current.Id);
        }
        else if (ResultList.SelectedItem is null) ShowDetails(null);
        else ShowChosen();
    }

    private async void OnResultSelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppress) return;
        if (ResultList.SelectedItem is not null)
        {
            Tabs.SelectedIndex = 0;
            if (_sourceNarrow && _sourceDrawerOpen) SetSourceDrawer(false);
        }
        if (ResultList.SelectedItem is OnlineResultItem { Success: true } item) await LoadDetailsAsync(item.Id);
        else ShowDetails(null);
        UpdateAvailability();
    }

    private async Task LoadDetailsAsync(string resultId)
    {
        try
        {
            if (!_details.TryGetValue(resultId, out var details))
            {
                details = (await App.Bridge!.RequestAsync("online.result", new { result_id = resultId })).Clone();
                _details[resultId] = details;
            }
            if ((ResultList.SelectedItem as OnlineResultItem)?.Id == resultId) { _detailsFor = resultId; ShowDetails(details); }
        }
        catch (Exception ex) { Say($"无法读取解析详情：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
    }

    /// <summary>Which of the three panels of the right side shows: the chosen video, why a link failed, or the hint.</summary>
    private void ShowChosen()
    {
        var selected = ResultList.SelectedItem as OnlineResultItem;
        var hasDetails = selected is { Success: true } && _detailsFor == selected.Id;
        DetailsScroll.Visibility = hasDetails ? Visibility.Visible : Visibility.Collapsed;
        var failed = selected is { Failed: true };
        FailureScroll.Visibility = failed ? Visibility.Visible : Visibility.Collapsed;
        if (selected is { Failed: true } item)
        {
            FailureTitle.Text = item.Title;
            FailureText.Text = item.Error.Length > 0 ? item.Error : "解析失败。";
            // Only what the host says can help is offered; an older host lists nothing and the re-parse stays.
            var actions = item.RecoveryActions;
            RecoverNoCookieButton.Visibility = actions.Contains("retry_without_cookies") ? Visibility.Visible : Visibility.Collapsed;
            RecoverRefreshButton.Visibility = actions.Contains("refresh_cookies") ? Visibility.Visible : Visibility.Collapsed;
            RecoverReparseButton.Visibility = Visibility.Visible;
        }
        UnavailableState.Visibility = !_available ? Visibility.Visible : Visibility.Collapsed;
        ChosenEmpty.Visibility = hasDetails || failed || !_available ? Visibility.Collapsed : Visibility.Visible;
        ChosenEmpty.Message = selected is { Success: false, Failed: false } ? "这个链接还在解析" : "解析后在这里确认视频信息";
        if (!hasDetails)
        {
            DetailTitle.Text = selected?.Title ?? "未选择解析结果";
            DetailMeta.Text = failed ? "解析失败" : string.Empty;
        }
        UpdateAvailability();
    }

    private void ShowDetails(JsonElement? details)
    {
        if (details is null || details.Value.ValueKind != JsonValueKind.Object)
        {
            _detailsFor = null;
            ++_estimateSequence;
            ++_thumbnailSequence;
            ThumbnailImage.Source = null;
            ThumbnailImage.Visibility = Visibility.Collapsed;
            ThumbnailText.Visibility = Visibility.Visible;
            ThumbnailText.Text = "暂无封面";
            _selectionOk = false;
            ShowChosen();
            return;
        }
        var d = details.Value;
        DetailTitle.Text = d.Str("title");
        DetailMeta.Text = string.Join(" · ", new[] { d.Str("uploader"), d.Str("duration") }.Where(text => text.Length > 0));
        var videos = d.Items("videos").Select(v => new ChoiceItem(v.Str("format_id"), v.Str("label"))).ToList();
        _muxedVideos.Clear();
        foreach (var v in d.Items("videos").Where(v => v.Bool("muxed"))) _muxedVideos.Add(v.Str("format_id"));
        ParameterUploaderText.Text = d.Str("uploader") is { Length: > 0 } uploader ? uploader : "-";
        ParameterDurationText.Text = d.Str("duration") is { Length: > 0 } duration ? duration : "-";
        var audios = d.Items("audios").Select(v => new ChoiceItem(v.Str("format_id"), v.Str("label"))).ToList();
        var subtitles = d.Items("subtitles").Select(v => new ChoiceItem($"{v.Str("language")}|{(v.Bool("automatic") ? 1 : 0)}", v.Str("label"))).ToList();
        DetailStreams.Text = $"{videos.Count} 视频流 / {audios.Count} 音频流";
        DetailSubtitles.Text = subtitles.Count == 0 ? "无在线字幕" : string.Join("、", subtitles.Select(item => item.Label));
        DetailSize.Text = "正在估算默认画质…";
        _suppress = true;
        VideoBox.ItemsSource = videos;
        AudioBox.ItemsSource = audios;
        SubtitleBox.ItemsSource = subtitles;
        var defaults = d.Obj("default");
        VideoBox.SelectedItem = videos.FirstOrDefault(item => item.Value == defaults.Str("video_format_id")) ?? videos.FirstOrDefault();
        AudioBox.SelectedItem = audios.FirstOrDefault(item => item.Value == defaults.Str("audio_format_id")) ?? audios.FirstOrDefault();
        SubtitleBox.SelectedItem = subtitles.FirstOrDefault();
        _suppress = false;
        SubtitleBox.IsEnabled = subtitles.Count > 0;
        SubtitleBox.PlaceholderText = subtitles.Count > 0 ? string.Empty : "该视频没有可用的在线字幕";
        FilenameBox.Text = d.Str("title");
        OutputBox.Text = d.Str("output_dir", _defaultOutput);
        ThumbnailCheck.IsChecked = d.Bool("download_thumbnail", true);
        _ = LoadThumbnailAsync(d.Str("result_id"), d.Str("thumbnail_data"));
        ShowChosen();
        _ = UpdateSizeAsync();
    }

    /// <summary>O12: only bounded image bytes from the host are decoded; this page makes no image HTTP request.</summary>
    private async Task LoadThumbnailAsync(string resultId, string data)
    {
        ++_thumbnailSequence;
        ThumbnailImage.Source = null;
        ThumbnailImage.Visibility = Visibility.Collapsed;
        ThumbnailText.Visibility = Visibility.Visible;
        ThumbnailText.Text = "加载封面…";
        if (resultId.Length == 0 || App.Bridge?.IsConnected != true) { ThumbnailText.Text = "暂无封面"; return; }
        try
        {
            if (data.Length == 0)
            {
                var reply = await App.Bridge.RequestAsync("online.thumbnail", new { result_id = resultId }, mutation: true);
                data = reply.Str("data");
                // "loading": the cover arrives later as the event online.thumbnail_ready; "unavailable": there is none.
                if (data.Length == 0 && reply.Str("state") != "loading" && reply.Str("state") != "busy") ThumbnailText.Text = "暂无封面";
            }
            await ShowThumbnailDataAsync(resultId, data);
        }
        catch (Exception) { ThumbnailText.Text = "暂无封面"; /* An optional preview failure does not prevent downloading. */ }
    }

    private async Task ShowThumbnailDataAsync(string resultId, string data)
    {
        if (_detailsFor != resultId) return;
        if (data.Length == 0 || data.Length > 180000) { if (data.Length == 0) ThumbnailText.Text = "暂无封面"; return; }
        var sequence = ++_thumbnailSequence;
        try
        {
            var bytes = Convert.FromBase64String(data);
            if (bytes.Length > 128 * 1024) return;
            using var stream = new InMemoryRandomAccessStream();
            using (var writer = new DataWriter(stream.GetOutputStreamAt(0)))
            {
                writer.WriteBytes(bytes);
                await writer.StoreAsync();
                await writer.FlushAsync();
                writer.DetachStream();
            }
            stream.Seek(0);
            var bitmap = new BitmapImage { DecodePixelHeight = 192 };
            await bitmap.SetSourceAsync(stream);
            if (sequence != _thumbnailSequence || _detailsFor != resultId) return;
            ThumbnailImage.Source = bitmap;
            ThumbnailImage.Visibility = Visibility.Visible;
            ThumbnailText.Visibility = Visibility.Collapsed;
        }
        catch (Exception) { if (sequence == _thumbnailSequence) { ThumbnailImage.Visibility = Visibility.Collapsed; ThumbnailText.Visibility = Visibility.Visible; ThumbnailText.Text = "暂无封面"; } }
    }

    /// <summary>O11: total estimated size and final container of the chosen combination, computed by the host.</summary>
    private async Task UpdateSizeAsync()
    {
        var sequence = ++_estimateSequence;
        if (ResultList.SelectedItem is not OnlineResultItem { Success: true } result || App.Bridge?.IsConnected != true)
        {
            _selectionOk = false;
            ShowSelection("-", "无可用格式");
            return;
        }
        var audioOnly = AudioOnlyCheck.IsChecked == true;
        UpdateStreamBoxes();
        try
        {
            var reply = await App.Bridge.RequestAsync("online.estimate", HostUi.Args(
                ("result_id", result.Id), ("video_format_id", audioOnly ? null : (VideoBox.SelectedItem as ChoiceItem)?.Value),
                ("audio_format_id", (AudioBox.SelectedItem as ChoiceItem)?.Value), ("audio_only", audioOnly)));
            if (sequence != _estimateSequence || (ResultList.SelectedItem as OnlineResultItem)?.Id != result.Id) return;
            _selectionOk = reply.Bool("ok");
            if (_parametersDialog is null) DetailSize.Text = _selectionOk ? reply.Str("size") : reply.Str("message");
            ShowSelection(_selectionOk ? reply.Str("size") : "-", reply.Str("container", "无可用格式"));
        }
        catch (Exception) { if (sequence == _estimateSequence) { _selectionOk = false; ShowSelection("-", "无可用格式"); } }
    }

    /// <summary>Qt's 输出容器 / 预计大小 rows and its one error line under the form.</summary>
    private void ShowSelection(string size, string container)
    {
        ParameterSizeText.Text = size;
        ParameterContainerText.Text = container;
        ParameterNoticeText.Text = _selectionOk ? string.Empty : "当前选择没有可下载的音视频流。";
        UpdateAvailability();
    }

    /// <summary>As in Qt: audio-only disables the video choice; a video stream that carries audio disables the audio choice.</summary>
    private void UpdateStreamBoxes()
    {
        var audioOnly = AudioOnlyCheck.IsChecked == true;
        VideoBox.IsEnabled = !audioOnly;
        AudioBox.IsEnabled = audioOnly || !(VideoBox.SelectedItem is ChoiceItem video && _muxedVideos.Contains(video.Value));
    }

    private async void OnFormatSelectionChanged(object sender, SelectionChangedEventArgs e) { if (!_suppress) await UpdateSizeAsync(); }
    private async void OnAudioOnlyChanged(object sender, RoutedEventArgs e) => await UpdateSizeAsync();
    private void OnSubtitleSelectionChanged(object sender, SelectionChangedEventArgs e) { if (!_suppress) UpdateAvailability(); }
    private void OnParameterTextChanged(object sender, TextChangedEventArgs e) { if (_selectionOk) ParameterNoticeText.Text = string.Empty; }

    private async void OnPickOutputClick(object sender, RoutedEventArgs e)
    {
        try
        {
            var folder = await HostUi.PickFolderAsync();
            if (folder is not null) OutputBox.Text = folder;
        }
        catch (Exception ex) { Say($"无法打开文件夹选择器：{ex.Message}", InfoBarSeverity.Error); }
    }

    private async Task EnqueueAsync(string mode)
    {
        if (ResultList.SelectedItem is not OnlineResultItem { Success: true } result) return;
        var video = VideoBox.SelectedItem as ChoiceItem;
        var audio = AudioBox.SelectedItem as ChoiceItem;
        object? subtitle = null;
        if (mode == "subtitle")
        {
            if (SubtitleBox.SelectedItem is not ChoiceItem track) { Say("该视频没有可下载的在线字幕。", InfoBarSeverity.Warning); return; }
            var parts = track.Value.Split('|');
            subtitle = new { language = parts[0], automatic = parts.Length > 1 && parts[1] == "1" };
        }
        var audioOnly = AudioOnlyCheck.IsChecked == true;
        await RunAsync(async () =>
        {
            var reply = await App.Bridge!.RequestAsync("online.enqueue", HostUi.Args(
                ("result_id", result.Id), ("mode", mode), ("video_format_id", audioOnly ? null : video?.Value),
                ("audio_format_id", audio?.Value), ("audio_only", audioOnly), ("subtitle", subtitle),
                ("output_dir", OutputBox.Text.Trim().Length > 0 ? OutputBox.Text.Trim() : null),
                ("filename", FilenameBox.Text.Trim().Length > 0 ? FilenameBox.Text.Trim() : null),
                ("download_thumbnail", ThumbnailCheck.IsChecked == true)), mutation: true, timeout: TimeSpan.FromSeconds(30));
            ApplySnapshot(reply.Obj("snapshot"));
            Tabs.SelectedIndex = 1;
            Say(reply.Int("resumable_bytes") > 0 ? "已加入下载队列，检测到未完成的下载，将继续下载。" : "已加入下载队列。", InfoBarSeverity.Success);
        });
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

    private void UpdateParseBar(bool connected, bool free, bool hasDetails)
    {
        ParseBar.Summary = !connected ? "没有连接到后台服务。" : hasDetails ? "可选择下载参数并加入队列。" : "选中一个解析成功的视频后可加入队列。";
        ParseBar.Detail = string.Empty;
        var progress = QueueText.Percent(_parseDone, _parseTotal);
        ParseBar.ProgressVisible = _parsing;
        ParseBar.IsIndeterminate = _parsing && progress is null;
        ParseBar.ProgressValue = progress ?? 0;
        if (_parsing && _parseTotal > 0) ParseBar.Detail = QueueText.ParseBatch(_parseDone, _parseTotal) + (ParseBar.Detail.Length > 0 ? " · " + ParseBar.Detail : string.Empty);
        QueueButton.IsEnabled = free && hasDetails && _parametersDialog is null;
        var canDownload = free && hasDetails && _selectionOk && (ResultList.SelectedItem as OnlineResultItem)?.Id == _parameterResultId;
        if (_parametersDialog is not null)
            _parametersDialog.IsPrimaryButtonEnabled = _parametersDialog.IsSecondaryButtonEnabled = canDownload;
        SubtitleDownloadButton.IsEnabled = canDownload && SubtitleBox.Items.Count > 0;
        ParseProgressText.Visibility = _parsing ? Visibility.Visible : Visibility.Collapsed;
        ParseProgressText.Text = _parseTotal > 0 ? QueueText.ParseBatch(_parseDone, _parseTotal) : "正在解析…";
    }

    private void UpdateAvailability()
    {
        if (!_ready) return;
        var connected = App.Bridge?.IsConnected == true;
        var free = connected && !_busy && _available;
        var tasks = SelectedTasks;
        // parse: the same button parses and cancels; cancelling is an interrupt, so it works while a request is in flight
        ParseText.Text = _parsing ? "取消解析" : "解析视频";
        ParseButton.Style = (Style)Application.Current.Resources[_parsing ? "VrfSecondaryButtonStyle" : "VrfAccentButtonStyle"];
        IconBinding.SetName(ParseIcon, _parsing ? "Cancel" : "Search");
        AutomationPropertiesName(ParseButton, ParseText.Text);
        ParseButton.IsEnabled = _parsing ? connected : free && UrlBox.Text.Trim().Length > 0;
        PasteAddButton.IsEnabled = PasteReplaceButton.IsEnabled = !_parsing;
        RemoveResultButton.IsEnabled = free && ResultList.SelectedItem is OnlineResultItem { State: not ("waiting" or "parsing") };
        var hasDetails = DetailsScroll.Visibility == Visibility.Visible;
        UpdateParseBar(connected, free, hasDetails);
        UpdateQueueAvailability(connected, free, tasks);
        UpdateOptionsAvailability(connected, free);
        RefreshPartialsButton.IsEnabled = connected;
        ClearPartialsInlineButton.IsEnabled = free;
    }

    private static void AutomationPropertiesName(DependencyObject element, string name) =>
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(element, name);
}
