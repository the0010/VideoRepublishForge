using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>Text alignment (existing text paired with media) and folder monitoring of the speech page.</summary>
public sealed partial class SpeechPage
{
    private bool _monitorActive;
    private bool _monitorStopping;

    private void UpdatePairDetail()
    {
        var chosen = SelectedPairs;
        PairBadge.Visibility = Visibility.Collapsed;
        PairSourceText.Text = PairMediaText.Text = string.Empty;
        if (chosen.Count == 0)
        {
            PairTitle.Text = "全部配对";
            PairFeedbackText.Text = "选择左侧配对查看详情；未选择时为全部待处理配对生成字幕。";
            return;
        }
        if (chosen.Count > 1)
        {
            PairTitle.Text = $"已选 {chosen.Count} 组配对";
            PairFeedbackText.Text = "生成字幕时只处理选中的配对。";
            return;
        }
        var item = chosen[0];
        var source = _textSources.GetValueOrDefault(item.Id, item.Kind == "direct" ? "已有 SRT" : "已有文本");
        PairTitle.Text = $"{source} → {item.Name}";
        PairSourceText.Text = source;
        PairMediaText.Text = item.Path;
        PairBadge.Kind = item.BadgeKind;
        PairBadge.Text = item.BadgeText;
        PairBadge.Visibility = Visibility.Visible;
        var lines = new List<string>();
        if (item.Detail.Length > 0) lines.Add(item.Detail);
        if (item.OutputPath.Length > 0) lines.Add($"输出：{item.OutputPath}");
        PairFeedbackText.Text = lines.Count > 0 ? string.Join("\n", lines) : "就绪。模型与语言在“设置 → 语音转字幕 → Qwen 对齐”中调整。";
    }

    private void OnViewPairLogClick(object sender, RoutedEventArgs e)
    {
        var before = _suppress;
        _suppress = true;
        QueueList.SelectedItems.Clear();
        _suppress = before;
        _logItemOverride = SelectedPairs.FirstOrDefault();
        Tabs.SelectedIndex = 0;
        _logExpanded = true;
        UpdateDetail();
        UpdateLogScopeFromSelection();
    }

    // ---- text alignment (S10-S13) ----------------------------------------------------------
    private async void OnPickAlignOutputClick(object sender, RoutedEventArgs e)
    {
        try
        {
            var folder = await HostUi.PickFolderAsync();
            if (folder is not null) AlignOutputBox.Text = folder;
        }
        catch (Exception ex) { Say($"无法打开文件夹选择器：{ex.Message}", InfoBarSeverity.Error); }
    }

    private async void OnAddPairClick(object sender, RoutedEventArgs e)
    {
        var mediaBox = new TextBox { Header = "对应音视频", PlaceholderText = "选择与文本一致的音视频文件", HorizontalAlignment = HorizontalAlignment.Stretch };
        if (SelectedPairs.Count == 1) mediaBox.Text = SelectedPairs[0].Path;
        var mediaPick = PageKit.Btn("选择音视频…", async (_, _) =>
        {
            try { var file = await HostUi.PickFileAsync(MediaExtensions); if (file is not null) mediaBox.Text = file; }
            catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); }
        });
        var sources = new List<ChoiceItem> { new("file", "导入 SRT / TXT 文件"), new("paste", "手动输入 / 粘贴全文"), new("preview", "取翻译页当前预览原文") };
        var sourceBox = new ComboBox { Header = "文本来源", ItemsSource = sources, SelectedIndex = 0, HorizontalAlignment = HorizontalAlignment.Stretch };
        var fileBox = new TextBox { Header = "SRT / TXT 文件", HorizontalAlignment = HorizontalAlignment.Stretch };
        var filePick = PageKit.Btn("选择文本…", async (_, _) =>
        {
            try { var file = await HostUi.PickFileAsync(".srt", ".txt"); if (file is not null) fileBox.Text = file; }
            catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); }
        });
        var fileRow = new Grid { ColumnSpacing = 8 };
        fileRow.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        fileRow.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        filePick.VerticalAlignment = VerticalAlignment.Bottom;
        Grid.SetColumn(filePick, 1);
        fileRow.Children.Add(fileBox);
        fileRow.Children.Add(filePick);
        var pasteBox = new TextBox
        {
            Header = "完整原文（须与音视频的语音一致）", AcceptsReturn = true, TextWrapping = TextWrapping.Wrap,
            MinHeight = 120, MaxHeight = 240, Visibility = Visibility.Collapsed,
        };
        var previewInfo = PageKit.Muted("读取翻译页当前打开字幕的原文（含你对原文行的修改）。");
        var previewCheck = PageKit.Btn("检查当前预览原文", async (_, _) =>
        {
            try
            {
                var info = await App.Bridge!.RequestAsync("speech.preview_source", new { });
                previewInfo.Text = info.Bool("available")
                    ? $"可用：{info.Str("title")}，共 {info.Int("line_count")} 条字幕。添加时会取当时的原文。"
                    : info.Str("message");
            }
            catch (Exception ex) { previewInfo.Text = HostUi.Describe(ex); }
        });
        var previewPanel = new StackPanel { Spacing = 6, Visibility = Visibility.Collapsed };
        previewPanel.Children.Add(previewCheck);
        previewPanel.Children.Add(previewInfo);
        var error = new TextBlock { Style = (Style)Application.Current.Resources["VrfDangerTextStyle"], IsTextSelectionEnabled = true };
        void RefreshSource()
        {
            var kind = (sourceBox.SelectedItem as ChoiceItem)?.Value;
            fileRow.Visibility = kind == "file" ? Visibility.Visible : Visibility.Collapsed;
            pasteBox.Visibility = kind == "paste" ? Visibility.Visible : Visibility.Collapsed;
            previewPanel.Visibility = kind == "preview" ? Visibility.Visible : Visibility.Collapsed;
        }
        sourceBox.SelectionChanged += (_, _) => RefreshSource();
        var form = new StackPanel { Spacing = 10, MinWidth = 440 };
        form.Children.Add(PageKit.Muted("重新生成将丢弃旧时间，原文须与音轨一致。长音视频先由 Qwen ASR 定位全文，再分段对齐；需已安装所选 ASR 模型和对齐模型。"));
        form.Children.Add(mediaBox);
        form.Children.Add(mediaPick);
        form.Children.Add(sourceBox);
        form.Children.Add(fileRow);
        form.Children.Add(pasteBox);
        form.Children.Add(previewPanel);
        form.Children.Add(error);
        var dialog = HostUi.CreateDialog(XamlRoot, "添加 TXT / SRT 并配对音视频", new ScrollViewer { Content = form, MaxHeight = 520 },
            primary: "添加到任务", close: "取消", defaultButton: ContentDialogButton.Primary);
        JsonElement? added = null;
        dialog.PrimaryButtonClick += async (_, args) =>
        {
            var deferral = args.GetDeferral();
            try
            {
                var kind = (sourceBox.SelectedItem as ChoiceItem)?.Value ?? "file";
                object source = kind switch
                {
                    "paste" => new { kind, text = pasteBox.Text },
                    "preview" => new { kind },
                    _ => new { kind, text_path = fileBox.Text.Trim() },
                };
                var result = await App.Bridge!.RequestAsync("speech.add_alignment",
                    new { media_path = mediaBox.Text.Trim(), text_source = source }, mutation: true, timeout: TimeSpan.FromSeconds(30));
                added = result.Clone();
            }
            catch (Exception ex)
            {
                error.Text = HostUi.Describe(ex);
                args.Cancel = true;
            }
            finally { deferral.Complete(); }
        };
        RefreshSource();
        await dialog.ShowAsync();
        if (added is { } result2)
        {
            ApplySnapshot(result2.Obj("snapshot"));
            Tabs.SelectedIndex = 1;
            Say(result2.Bool("replaced") ? "已替换该音视频原有的文本配对。" : "已添加文本配对。点击“生成字幕”开始；对齐语言位于“设置 → 语音转字幕 → Qwen 对齐”。", InfoBarSeverity.Success);
        }
    }

    private async Task StartPairsAsync()
    {
        var chosen = SelectedPairs.Where(item => item.Kind == "align" && !item.Active).Select(item => item.Id).ToList();
        var ids = chosen.Count > 0 ? chosen
            : _pairItems.Where(item => item.Kind == "align" && Startable(item)).Select(item => item.Id).ToList();
        if (ids.Count == 0) { Say("没有可生成字幕的配对。请先添加文本与媒体。", InfoBarSeverity.Warning); return; }
        var output = AlignOutputBox.Text.Trim();
        await RunAsync(async () =>
        {
            if (!await SaveParamsAsync(false)) return;
            var result = await App.Bridge!.RequestAsync("speech.start",
                HostUi.Args(("item_ids", ids), ("audio_track", AudioTrack), ("output_dir", output.Length > 0 ? output : null)),
                mutation: true, timeout: TimeSpan.FromSeconds(60));
            ApplySnapshot(result.Obj("snapshot"));
            Say($"已开始为 {ids.Count} 组配对生成字幕时间。", InfoBarSeverity.Informational);
        });
    }

    private async void OnDirectOutputClick(object sender, RoutedEventArgs e)
    {
        string? file;
        try { file = await HostUi.PickFileAsync(".srt"); }
        catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
        if (file is null) return;
        var output = AlignOutputBox.Text.Trim();
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("speech.direct_output",
                HostUi.Args(("path", file), ("output_dir", output.Length > 0 ? output : null)), mutation: true, timeout: TimeSpan.FromSeconds(60));
            ApplySnapshot(result.Obj("snapshot"));
            var follow = result.Str("message");
            Say($"已直接输出原 SRT（保持原时间）：{result.Str("output_path")}" + (follow.Length > 0 ? "。" + follow : string.Empty),
                follow.Length > 0 && !result.Bool("imported") ? InfoBarSeverity.Warning : InfoBarSeverity.Success);
        });
    }

    // ---- folder monitoring (S06) -----------------------------------------------------------
    private void ApplyMonitor(JsonElement monitor)
    {
        if (monitor.ValueKind != JsonValueKind.Object) return;
        _monitorActive = monitor.Bool("active");
        var pending = monitor.Int("pending_files");
        MonitorStatusText.Text = monitor.Str("status") + (_monitorActive && pending > 0 ? $" · 等待文件稳定 {pending} 个" : string.Empty);
        MonitorToggleButton.Content = _monitorActive ? "停止监听" : "开启监听";
        // The queue grows by itself while a folder is watched, so every sub-page says so.
        MonitorBar.Message = _monitorActive ? $"{monitor.Str("folder")}（{monitor.Str("status")}）" : string.Empty;
        MonitorBar.IsOpen = _monitorActive;
        if (_monitorActive)
        {
            var before = _suppress;
            _suppress = true;
            MonitorFolderBox.Text = monitor.Str("folder");
            MonitorIntervalBox.Value = monitor.Int("interval_seconds", 30);
            if (MonitorTriggerBox.ItemsSource is IEnumerable<ChoiceItem> triggers)
                MonitorTriggerBox.SelectedItem = triggers.FirstOrDefault(item => item.Value == monitor.Int("trigger_mode", 2).ToString());
            _suppress = before;
        }
    }

    private void UpdateMonitorAvailability(bool connected)
    {
        MonitorToggleButton.IsEnabled = connected && !_monitorStopping && (_monitorActive || (!_busy && !_running && !_stopping));
        MonitorStopButton.IsEnabled = connected && _monitorActive && !_monitorStopping;
        var editable = !_monitorActive && !_running && !_busy;
        MonitorFolderBox.IsEnabled = editable;
        PickMonitorFolderButton.IsEnabled = editable;
        MonitorTriggerBox.IsEnabled = editable;
        MonitorIntervalBox.IsEnabled = editable;
    }

    private async void OnPickMonitorFolderClick(object sender, RoutedEventArgs e)
    {
        try
        {
            var folder = await HostUi.PickFolderAsync();
            if (folder is not null) MonitorFolderBox.Text = folder;
        }
        catch (Exception ex) { Say($"无法打开文件夹选择器：{ex.Message}", InfoBarSeverity.Error); }
    }

    private async void OnMonitorToggleClick(object sender, RoutedEventArgs e)
    {
        if (_monitorActive)
        {
            if (_monitorStopping || App.Bridge?.IsConnected != true) return;
            _monitorStopping = true;
            UpdateAvailability();
            try
            {
                await PageKit.RunImmediate(async () =>
                {
                    ApplySnapshot((await App.Bridge!.RequestAsync("speech.monitor_stop", new { }, mutation: true)).Obj("snapshot"));
                    Say("已停止监听。正在转录的文件会继续完成，尚未开始的文件不再转录。", InfoBarSeverity.Informational);
                }, message => Say(message, InfoBarSeverity.Error), "停止监听未完成");
            }
            finally { _monitorStopping = false; UpdateAvailability(); }
            return;
        }
        await RunAsync(async () =>
        {
            var folder = MonitorFolderBox.Text.Trim();
            if (folder.Length == 0) { Say("请先选择监听文件夹。", InfoBarSeverity.Warning); return; }
            var trigger = MonitorTriggerBox.SelectedItem is ChoiceItem item ? int.Parse(item.Value) : 2;
            var interval = double.IsNaN(MonitorIntervalBox.Value) ? 30 : (int)MonitorIntervalBox.Value;
            if (!await SaveParamsAsync(false)) return;
            var reply = await App.Bridge!.RequestAsync("speech.monitor_start",
                new { folder, trigger_mode = trigger, interval_seconds = interval }, mutation: true, timeout: TimeSpan.FromSeconds(30));
            ApplySnapshot(reply.Obj("snapshot"));
            Say("已开始监听：文件夹里现有的和新出现的音视频会自动加入并转录。", InfoBarSeverity.Success);
        });
    }
}
