using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// The existing controls are shared by the speech workspace and its settings routes. Advanced and automation values are built
/// from the host's table (<see cref="ParamForm"/>). All of them are one set. As in Qt there is no save bar: a change is written about 0.6 s after the
/// last edit (and by the "保存设置" button of the settings header, before a start, when the page is left and when the window closes); the host
/// validates every value and names the field it refuses (the page marks that field and says why, without taking the focus from where the user is typing).
/// </summary>
public sealed partial class SpeechPage
{
    private static readonly string[] TimedFormats = { "srt", "vtt", "lrc", "json", "csv", "txt" };
    private static readonly string[] TextFormats = { "txt", "json" };
    private static readonly string[] DefaultLanguages = { "auto", "en", "zh", "ja", "ko", "fr", "de", "es", "pt", "ru", "it", "ar", "th", "vi", "id" };

    private readonly ParamForm _form = new();
    private JsonElement _params;
    private JsonElement _backendHints;
    private bool _ready;

    // ---- loading the host's values ---------------------------------------------------------
    private void LoadParams(JsonElement p)
    {
        if (p.ValueKind != JsonValueKind.Object) return;
        _suppress = true;
        try
        {
            _params = p.Clone();
            _backendHints = p.Obj("backend_hints");
            EngineBox.ItemsSource = p.Items("engines").Select(e => new ChoiceItem(e.Str("id"), e.Str("label"))).ToList();
            EngineBox.SelectedItem = ((IEnumerable<ChoiceItem>)EngineBox.ItemsSource).FirstOrDefault(item => item.Value == p.Str("engine"));
            BackendBox.ItemsSource = p.Strings("backends");
            BackendBox.SelectedItem = p.Str("backend");
            WhisperFormatBox.ItemsSource = p.Strings("whisper_formats");
            WhisperFormatBox.SelectedItem = p.Str("whisper_output_format");
            var languages = p.Strings("whisper_languages");
            WhisperLanguageBox.ItemsSource = languages.Count > 0 ? languages.ToList() : DefaultLanguages.ToList();
            SetLanguage(p.Str("whisper_language", "auto"));
            QwenModelBox.ItemsSource = p.Strings("qwen_models");
            QwenModelBox.SelectedItem = p.Str("qwen_model_id");
            var qwenLanguages = new List<ChoiceItem> { new("", "自动检测") };
            qwenLanguages.AddRange(p.Strings("qwen_languages").Select(language => new ChoiceItem(language, language)));
            QwenLanguageBox.ItemsSource = qwenLanguages;
            QwenLanguageBox.SelectedItem = qwenLanguages.FirstOrDefault(item => item.Value == p.Str("qwen_language")) ?? qwenLanguages[0];
            var alignLanguages = new List<ChoiceItem> { new("", "请选择语言") };
            alignLanguages.AddRange(p.Strings("aligner_languages").Select(language => new ChoiceItem(language, language)));
            AlignerLanguageBox.ItemsSource = alignLanguages;
            AlignerLanguageBox.SelectedItem = alignLanguages.FirstOrDefault(item => item.Value == p.Str("aligner_language")) ?? alignLanguages[0];
            OutputBox.Text = p.Str("output_dir");
            ParallelBox.Value = p.Int("parallel", 2);
            WhisperModelBox.Text = p.Str("whisper_model");
            TranslateSwitch.IsOn = p.Bool("translate");
            VadSwitch.IsOn = p.Bool("vad_enabled", true);
            VadThresholdBox.Value = p.Num("vad_threshold", 0.55);
            WhisperAlignSwitch.IsOn = p.Str("whisper_aligner") != "none";
            QwenContextBox.Text = p.Str("qwen_context");
            QwenAlignSwitch.IsOn = p.Str("qwen_aligner") != "none";
            SelectOnlineTiming(p.Str("online_subtitle_timing", "original"));
            RefreshQwenFormats(p.Str("qwen_output_format"));
            AutoTranslateSwitch.IsOn = p.Bool("auto_translate", true);
            LoadMonitorParams(p);
            if (!_form.IsBuilt)
            {
                _form.Build(SettingsParameterSpec(p), SettingsHostForGroup,
                    async extensions => await HostUi.PickFileAsync(extensions), HostUi.PickFolderAsync,
                    RelocatedEntryHost, BareGroups, CollapsedGroups, InlineWords);
                BuildMirrorRows();
            }
            _form.Load(p.Obj("advanced"));
        }
        finally { _suppress = false; }
        ClearParamError();
        UpdatePanels();
        OnParamChanged();
    }

    private void LoadMonitorParams(JsonElement p)
    {
        if (_monitorActive) return;  // the running monitor's own values stay shown
        var triggers = p.Strings("monitor_triggers").Select((label, index) => new ChoiceItem(index.ToString(), label)).ToList();
        MonitorTriggerBox.ItemsSource = triggers;
        MonitorTriggerBox.SelectedItem = triggers.FirstOrDefault(item => item.Value == p.Int("monitor_trigger_mode", 2).ToString()) ?? triggers.LastOrDefault();
        MonitorFolderBox.Text = p.Str("monitor_folder");
        MonitorIntervalBox.Value = p.Int("monitor_interval", 30);
    }

    private void SetLanguage(string value)
    {
        var items = WhisperLanguageBox.ItemsSource as List<string>;
        var index = items?.IndexOf(value) ?? -1;
        if (index >= 0) WhisperLanguageBox.SelectedIndex = index;
        else
        {
            WhisperLanguageBox.SelectedIndex = -1;
            WhisperLanguageBox.Text = value;
        }
    }

    private string LanguageText()
    {
        var text = (WhisperLanguageBox.SelectedItem as string) ?? WhisperLanguageBox.Text ?? string.Empty;
        return text.Trim().Length == 0 ? "auto" : text.Trim();
    }

    private void RefreshQwenFormats(string? keep = null)
    {
        keep ??= QwenFormatBox.SelectedItem as string;
        var formats = QwenAlignSwitch.IsOn ? TimedFormats : TextFormats;
        QwenFormatBox.ItemsSource = formats;
        QwenFormatBox.SelectedItem = formats.Contains(keep ?? string.Empty) ? keep : formats[0];
    }

    private string CurrentEngine => (EngineBox.SelectedItem as ChoiceItem)?.Value ?? "whisper_cpp";

    /// <summary>Each engine has its own settings route, including when another engine is currently selected.</summary>
    private void UpdatePanels()
    {
        VadThresholdBox.IsEnabled = VadSwitch.IsOn;
        SyncAlignTiming();
        BackendHint.Text = BackendBox.SelectedItem is string backend ? _backendHints.Str(backend) : string.Empty;
        BackendHint.Visibility = BackendHint.Text.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    /// <summary>The current text of a basic parameter that the advanced table depends on.</summary>
    private string? ExternalParam(string key) => key switch
    {
        "vad_enabled" => ParamRules.Text(VadSwitch.IsOn),
        "whisper_output_format" => WhisperFormatBox.SelectedItem as string,
        _ => null,
    };

    // ---- what changed ----------------------------------------------------------------------
    /// <summary>Only the values that differ from what the host last reported.</summary>
    private Dictionary<string, object?> CollectChanges()
    {
        var changes = new Dictionary<string, object?>();
        if (_params.ValueKind != JsonValueKind.Object || !_ready) return changes;
        void Text(string key, string now) { if (now != _params.Str(key)) changes[key] = now; }
        void Flag(string key, bool now) { if (now != _params.Bool(key)) changes[key] = now; }
        var engine = CurrentEngine;
        if (engine != _params.Str("engine")) changes["engine"] = engine;
        if (BackendBox.SelectedItem is string backend) Text("backend", backend);
        Text("whisper_model", WhisperModelBox.Text.Trim());
        Text("whisper_language", LanguageText());
        Flag("translate", TranslateSwitch.IsOn);
        if (WhisperFormatBox.SelectedItem is string whisperFormat) Text("whisper_output_format", whisperFormat);
        Flag("vad_enabled", VadSwitch.IsOn);
        if (!double.IsNaN(VadThresholdBox.Value) && Math.Abs(Math.Round(VadThresholdBox.Value, 2) - _params.Num("vad_threshold", 0.55)) > 1e-9)
            changes["vad_threshold"] = Math.Round(VadThresholdBox.Value, 2);
        Text("output_dir", OutputBox.Text.Trim());
        if (!double.IsNaN(ParallelBox.Value) && (int)ParallelBox.Value != _params.Int("parallel", 2)) changes["parallel"] = (int)ParallelBox.Value;
        Flag("auto_translate", AutoTranslateSwitch.IsOn);
        if (QwenModelBox.SelectedItem is string qwenModel) Text("qwen_model_id", qwenModel);
        if (QwenLanguageBox.SelectedItem is ChoiceItem qwenLanguage) Text("qwen_language", qwenLanguage.Value);
        Text("qwen_context", QwenContextBox.Text);
        var whisperAligner = WhisperAlignSwitch.IsOn ? "qwen3_forced_aligner" : "none";
        if (whisperAligner != _params.Str("whisper_aligner")) changes["whisper_aligner"] = whisperAligner;
        var qwenAligner = QwenAlignSwitch.IsOn ? "qwen3_forced_aligner" : "none";
        if (qwenAligner != _params.Str("qwen_aligner")) changes["qwen_aligner"] = qwenAligner;
        if (QwenFormatBox.SelectedItem is string qwenFormat && (qwenFormat != _params.Str("qwen_output_format") || changes.ContainsKey("qwen_aligner")))
            changes["qwen_output_format"] = qwenFormat;
        if (AlignerLanguageBox.SelectedItem is ChoiceItem alignLanguage) Text("aligner_language", alignLanguage.Value);
        if (_onlineTimingBox.SelectedItem is ChoiceItem onlineTiming) Text("online_subtitle_timing", onlineTiming.Value);
        foreach (var (key, value) in _form.CollectChanges()) changes[key] = value;  // advanced, quality, automation
        if (!_monitorActive)
        {
            Text("monitor_folder", MonitorFolderBox.Text.Trim());
            if (MonitorTriggerBox.SelectedItem is ChoiceItem trigger && int.Parse(trigger.Value) != _params.Int("monitor_trigger_mode", 2))
                changes["monitor_trigger_mode"] = int.Parse(trigger.Value);
            if (!double.IsNaN(MonitorIntervalBox.Value) && (int)MonitorIntervalBox.Value != _params.Int("monitor_interval", 30))
                changes["monitor_interval"] = (int)MonitorIntervalBox.Value;
        }
        return changes;
    }

    /// <summary>Something was edited: the error of the last save no longer applies, the configuration line changes and the change is written after a moment.</summary>
    private void OnParamChanged()
    {
        if (_suppress || !_ready) return;
        ClearParamError();
        UpdateSummary();
        SetComponentStatus(DefaultComponentStatus);
        ScheduleParamSave();
    }

    private void UpdateSummary()
    {
        var engine = (EngineBox.SelectedItem as ChoiceItem)?.Label ?? string.Empty;
        var format = CurrentEngine == "whisper_cpp" ? WhisperFormatBox.SelectedItem as string ?? string.Empty : QwenFormatBox.SelectedItem as string ?? string.Empty;
        var summary = QueueText.ConfigSummary(engine, format, CurrentEngine == "whisper_cpp" ? LanguageText() : "auto",
            CurrentEngine == "whisper_cpp" && !double.IsNaN(ParallelBox.Value) ? (int)ParallelBox.Value : null);
        ParamSummaryText.Text = summary;
        UpdateStatusBar();
    }

    // ---- change notifications of the controls -----------------------------------------------
    private void OnParamEdited(object sender, TextChangedEventArgs e) => OnParamChanged();
    private void OnParamNumberChanged(NumberBox sender, NumberBoxValueChangedEventArgs args) => OnParamChanged();
    private void OnParamToggled(object sender, RoutedEventArgs e) => OnParamChanged();
    private void OnParamLostFocus(object sender, RoutedEventArgs e) => OnParamChanged();
    private void OnLanguageSubmitted(ComboBox sender, ComboBoxTextSubmittedEventArgs args) => OnParamChanged();

    private void OnParamSelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppress || !_ready) return;
        if (ReferenceEquals(sender, BackendBox)) UpdatePanels();
        OnParamChanged();
    }

    private void OnEngineChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppress || !_ready) return;
        UpdatePanels();
        OnParamChanged();
    }

    private void OnWhisperFormatChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppress || !_ready) return;
        _form.Refresh();      // the quality entries only apply to SRT
        OnParamChanged();
    }

    private void OnVadToggled(object sender, RoutedEventArgs e)
    {
        if (_suppress || !_ready) return;
        VadThresholdBox.IsEnabled = VadSwitch.IsOn;
        _form.Refresh();      // the VAD entries of the advanced table follow the switch
        OnParamChanged();
    }

    private void OnAlignToggled(object sender, RoutedEventArgs e)
    {
        if (_suppress || !_ready) return;
        UpdatePanels();
        OnParamChanged();
    }

    private void OnQwenAlignToggled(object sender, RoutedEventArgs e)
    {
        if (_suppress || !_ready) return;
        RefreshQwenFormats();
        UpdatePanels();
        OnParamChanged();
    }

    private void OnAudioTrackChanged(NumberBox sender, NumberBoxValueChangedEventArgs args)
    {
        if (_syncingTrack || double.IsNaN(sender.Value)) return;
        _syncingTrack = true;
        try
        {
            var other = ReferenceEquals(sender, AudioTrackBox) ? AlignTrackBox : AudioTrackBox;
            // Value="1" raises this inside InitializeComponent, before the other box exists.
            if (other is not null && other.Value != sender.Value) other.Value = sender.Value;
        }
        finally { _syncingTrack = false; }
    }

    private bool _syncingTrack;

    private int AudioTrack => double.IsNaN(AudioTrackBox.Value) ? 1 : (int)AudioTrackBox.Value;

    // ---- saving ----------------------------------------------------------------------------
    private const int ParamSaveDelayMs = 600;
    private Microsoft.UI.Dispatching.DispatcherQueueTimer? _paramSaveTimer;
    private Task<bool>? _paramSaving;

    private void ScheduleParamSave()
    {
        if (!_ready || CollectChanges().Count == 0) return;
        _paramSaveTimer ??= DispatcherQueue.CreateTimer();
        _paramSaveTimer.Stop();
        _paramSaveTimer.IsRepeating = false;
        _paramSaveTimer.Interval = TimeSpan.FromMilliseconds(ParamSaveDelayMs);
        _paramSaveTimer.Tick -= OnParamSaveTick;
        _paramSaveTimer.Tick += OnParamSaveTick;
        _paramSaveTimer.Start();
    }

    private async void OnParamSaveTick(Microsoft.UI.Dispatching.DispatcherQueueTimer sender, object args)
    {
        sender.Stop();
        await AutoSaveParamsAsync(announce: false);
    }

    /// <summary>Writes what changed without taking over the page (no busy state, the controls stay usable); a refused value is marked where it is.</summary>
    private async Task<bool> AutoSaveParamsAsync(bool announce)
    {
        if (_running || App.Bridge?.IsConnected != true) return false;
        while (_paramSaving is { IsCompleted: false } running) await running;
        var task = SaveParamsAsync(announce, auto: true);
        _paramSaving = task;
        return await task;
    }

    /// <summary>Writes the pending change now (leaving the settings, closing the window).</summary>
    public async Task FlushParamsAsync()
    {
        _paramSaveTimer?.Stop();
        if (_ready && CollectChanges().Count > 0) await AutoSaveParamsAsync(announce: false);
        else if (_paramSaving is { IsCompleted: false } running) await running;
    }

    /// <summary>The "保存设置" button of the speech settings header (Qt has it there): writes the pending change and says so.</summary>
    public async Task SaveNowAsync()
    {
        _paramSaveTimer?.Stop();
        if (_running) { Say("转录进行中，参数不可修改。", InfoBarSeverity.Warning); return; }
        await AutoSaveParamsAsync(announce: true);
    }

    /// <summary>
    /// Sends the changed values in one request. The host answers with the saved parameters, which become the baseline. A value the host
    /// refuses names its field: that field is marked and (unless <paramref name="auto"/>, a write after typing) brought into view, and false is returned (nothing was saved).
    /// An automatic write keeps the controls as they are - the user may be typing - and only takes over the host's answer where the box still shows what was sent.
    /// </summary>
    private async Task<bool> SaveParamsAsync(bool announce, bool auto = false)
    {
        var changes = CollectChanges();
        if (changes.Count == 0)
        {
            if (announce) Say("设置已保存。", InfoBarSeverity.Success);
            return true;
        }
        try
        {
            var result = await App.Bridge!.RequestAsync("speech.update_params", new { changes }, mutation: true);
            if (auto) KeepEditsAfterWrite(changes, result);
            else LoadParams(result);
            if (announce) Say("设置已保存；新的转录任务使用保存后的值，运行中的任务不受影响。", InfoBarSeverity.Success);
            return true;
        }
        catch (BridgeProtocolException ex) when (ex.Field is { } field)
        {
            ShowParamError(field, ex.Message, auto);
            return false;
        }
        catch (Exception ex) when (auto)
        {
            Say($"参数未能保存：{HostUi.Describe(ex)} 修改仍保留在页面上，下一次修改或离开设置时会重试。", InfoBarSeverity.Warning);
            return false;
        }
    }

    /// <summary>
    /// After an automatic write: the host's answer is the new baseline. The boxes keep what they show (the user may have gone on typing); when they still show exactly
    /// what was sent, the host's normalized values are shown instead.
    /// </summary>
    private void KeepEditsAfterWrite(Dictionary<string, object?> sent, JsonElement result)
    {
        var stillSent = CollectChanges();
        _params = result.Clone();
        _backendHints = result.Obj("backend_hints");
        _form.Rebase(result.Obj("advanced"));
        var untouched = stillSent.Count == sent.Count && stillSent.All(pair => sent.TryGetValue(pair.Key, out var value) && Equals(value, pair.Value));
        var remaining = CollectChanges();
        if (remaining.Count == 0) { ClearParamError(); UpdateSummary(); return; }
        // The host stored something other than what is shown, and nothing was typed since: show what was stored (otherwise the same write would repeat forever).
        if (untouched && !IsFocusInside(ParamBody)) { LoadParams(result); return; }
        if (!untouched) ScheduleParamSave();
    }

    private bool IsFocusInside(FrameworkElement area)
    {
        if (XamlRoot is null || Microsoft.UI.Xaml.Input.FocusManager.GetFocusedElement(XamlRoot) is not DependencyObject focused) return false;
        for (DependencyObject? node = focused; node is not null; node = Microsoft.UI.Xaml.Media.VisualTreeHelper.GetParent(node))
            if (ReferenceEquals(node, area)) return true;
        return false;
    }

    private async void OnResetAdvancedClick(object sender, RoutedEventArgs e)
    {
        if (!await PageKit.ConfirmAsync(XamlRoot, "恢复高级参数默认值？",
                "VAD 分段、计算与分段、解码、识别与输出、日志与诊断、提示路径与语法这些高级 Whisper 参数会恢复为程序默认值（质量处理、Qwen 参数和自动化设置不变），并立即保存。", "恢复并保存")) return;
        _paramSaveTimer?.Stop();
        await RunAsync(async () =>
        {
            LoadParams(await App.Bridge!.RequestAsync("speech.reset_advanced", new { }, mutation: true));
            Say("高级参数已恢复默认值并保存。", InfoBarSeverity.Success);
        });
    }

    // ---- a refused value --------------------------------------------------------------------
    private void ClearParamError() => _form.ClearErrors();

    /// <summary>The original control and the settings route it belongs to.</summary>
    private (FrameworkElement Element, string Route)? BasicField(string key) => key switch
    {
        "engine" => (EngineBox, "speech-engine"), "backend" => (BackendBox, "speech-whisper"), "whisper_model" => (WhisperModelBox, "speech-whisper"),
        "whisper_language" => (WhisperLanguageBox, "speech-whisper"), "whisper_output_format" => (WhisperFormatBox, "speech-whisper"),
        "vad_threshold" => (VadThresholdBox, "speech-whisper"), "vad_enabled" => (VadSwitch, "speech-whisper"), "translate" => (TranslateSwitch, "speech-whisper"),
        "parallel" => (ParallelBox, "speech-whisper"), "qwen_model_id" => (QwenModelBox, "speech-qwen"), "qwen_language" => (QwenLanguageBox, "speech-qwen"),
        "qwen_context" => (QwenContextBox, "speech-qwen"), "qwen_output_format" => (QwenFormatBox, "speech-qwen"),
        "aligner_language" => (AlignerLanguageBox, "speech-align"), "qwen_aligner" => (_alignTimingBox, "speech-align"), "whisper_aligner" => (_alignTimingBox, "speech-align"),
        "online_subtitle_timing" => (_onlineTimingBox, "speech-align"),
        "monitor_folder" => (MonitorFolderBox, "speech-monitor"), "monitor_trigger_mode" => (MonitorTriggerBox, "speech-monitor"), "monitor_interval" => (MonitorIntervalBox, "speech-monitor"),
        "auto_translate" => (AutoTranslateSwitch, "speech-monitor"),
        _ => null,
    };

    private void ShowParamError(string field, string message, bool auto = false)
    {
        if (auto)
        {
            // A write after typing: mark the field and say why, but stay where the user is.
            _form.ShowError(field, message, focus: false);
            Say($"参数未保存：{message}", InfoBarSeverity.Warning);
            return;
        }
        if (field == "output_dir")
        {
            if (_settingsActive) App.MainWindow?.NavigateTo("speech");
            Tabs.SelectedIndex = 0;
            OutputBox.StartBringIntoView();
            OutputBox.Focus(FocusState.Programmatic);
            Say(message, InfoBarSeverity.Warning);
            return;
        }
        if (_form.Has(field))
        {
            RevealSettingsField(SettingsRouteForField(field), message, () => _form.ShowError(field, message));
            return;
        }
        if (BasicField(field) is { } target)
        {
            RevealSettingsField(target.Route, message, () =>
            {
                target.Element.StartBringIntoView();
                target.Element.Focus(FocusState.Programmatic);
            });
            return;      // the notice says why; the field is in view
        }
        Say(message, InfoBarSeverity.Warning);   // a key this page cannot place: the notice is the only place it shows
    }

    // ---- pickers ----------------------------------------------------------------------------
    private async void OnPickOutputClick(object sender, RoutedEventArgs e)
    {
        try
        {
            var folder = await HostUi.PickFolderAsync();
            if (folder is not null) OutputBox.Text = folder;
        }
        catch (Exception ex) { Say($"无法打开文件夹选择器：{ex.Message}", InfoBarSeverity.Error); }
    }

    private void OnClearOutputClick(object sender, RoutedEventArgs e) => OutputBox.Text = string.Empty;

    private async void OnPickModelClick(object sender, RoutedEventArgs e)
    {
        try
        {
            var file = await HostUi.PickFileAsync(".bin");
            if (file is not null) WhisperModelBox.Text = file;
        }
        catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); }
    }

    // ---- preflight --------------------------------------------------------------------------
    private async void OnPreflightClick(object sender, RoutedEventArgs e) => await RunAsync(async () =>
    {
        if (!await SaveParamsAsync(false)) return;
        SetComponentStatus("正在后台检查模型与运行时…");
        var result = await App.Bridge!.RequestAsync("speech.preflight", new { mode = Tabs.SelectedIndex == 1 ? "align" : "transcribe" }, timeout: TimeSpan.FromSeconds(60));
        _preflight.Clear();
        foreach (var row in PreflightRowItem.From(result.Items("checks"))) _preflight.Add(row);
        PreflightList.Visibility = _preflight.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
        var ok = result.Bool("ok");
        SetComponentStatus(ok ? "模型与运行时已通过校验并锁定到本次任务" : "预检失败：" + SpeechRows.PreflightSummary(_preflight.Select(row => row.Severity)));
        PreflightSummary.Text = (ok ? "预检通过：" : "预检发现问题：") + SpeechRows.PreflightSummary(_preflight.Select(row => row.Severity));
        UpdateDetail();
        PreflightSummary.StartBringIntoView();
        Say(ok ? "预检通过：组件与模型就绪。" : "预检发现问题，详见右侧结果；缺少的组件可以在对应行点“前往组件页”安装。",
            ok ? InfoBarSeverity.Success : InfoBarSeverity.Warning);
    });
}
