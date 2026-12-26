using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Automation;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>Settings changes keep using the speech page's original controls, baseline and save transaction.</summary>
public sealed partial class SpeechPage
{
    private readonly Dictionary<string, UIElement> _settingsSections = new();
    private bool _settingsActive;
    private string? _settingsRoute;

    /// <summary>The shell selects this settings route when a refused field belongs to another section.</summary>
    public event Action<string>? SettingsRouteRequested;

    private readonly StackPanel _vadModelHost = new() { Spacing = 8 };
    private readonly StackPanel _progressHost = new() { Spacing = 8 };
    private readonly StackPanel _qwenDirHost = new() { Spacing = 8 };
    private readonly StackPanel _alignDirHost = new() { Spacing = 8 };
    private readonly StackPanel _repairHost = new() { Orientation = Orientation.Horizontal, Spacing = 8 };
    private readonly StackPanel _srtTextHost = new() { Spacing = 8 };
    private readonly StackPanel _duplicateHost = new() { Orientation = Orientation.Horizontal, Spacing = 8 };

    // Qt: the status line of the engine route ("模型与运行时会在启动前校验", changing while the models and runtimes are checked) and the one mirror group of the Qwen alignment route.
    private const string DefaultComponentStatus = "模型与运行时会在启动前校验";
    private readonly TextBlock _componentStatus = new() { Text = DefaultComponentStatus, VerticalAlignment = VerticalAlignment.Center, TextWrapping = TextWrapping.Wrap, Style = (Style)Application.Current.Resources["VrfMutedTextStyle"] };
    private readonly StackPanel _mirrorBody = new() { Spacing = 0 };
    private readonly ComboBox _qwenModelMirror = new() { MinWidth = 240, MaxWidth = 360, HorizontalAlignment = HorizontalAlignment.Left };
    private readonly TextBox _qwenContextMirror = new() { Width = 280, HorizontalAlignment = HorizontalAlignment.Left, PlaceholderText = "可选识别上下文" };
    private bool _mirrorGuard;

    /// <summary>Entries that share a line with their neighbours, as in Qt: the text before and after the control.</summary>
    private static readonly Dictionary<string, (string Lead, string Trail)> InlineWords = new()
    {
        ["repair_enabled"] = (string.Empty, string.Empty),
        ["repair_min_duration_ms"] = ("最小时长:", "ms"),
        ["repair_max_duration_ratio"] = ("最大比例:", string.Empty),
        ["duplicate_warning_enabled"] = (string.Empty, string.Empty),
        ["duplicate_warning_threshold"] = ("重复阈值:", "条"),
    };

    private void SetComponentStatus(string text) => _componentStatus.Text = text.Length > 0 ? text : DefaultComponentStatus;

    // Qt: ONE "转录字幕时间" box for the selected engine (alignment_by_engine) and the "在线字幕" box. The two switches of the page stay as the state holders
    // of the two engines (whisper_aligner / qwen_aligner); the box reads and writes the one of the engine chosen in 转录引擎.
    private readonly ComboBox _alignTimingBox = new() { MinWidth = 260, DisplayMemberPath = "Label" };
    private readonly ComboBox _onlineTimingBox = new() { MinWidth = 260, DisplayMemberPath = "Label" };
    private bool _timingSync;

    private void BuildTimingBoxes()
    {
        _alignTimingBox.ItemsSource = new List<ChoiceItem> { new("none", "保留识别时间（Qwen 仅输出文本）"), new("qwen3_forced_aligner", "Qwen 重新生成字幕时间") };
        _alignTimingBox.SelectedIndex = 0;
        _alignTimingBox.SelectionChanged += (_, _) =>
        {
            if (_timingSync || _suppress || !_ready || _alignTimingBox.SelectedIndex < 0) return;
            var on = _alignTimingBox.SelectedIndex == 1;
            if (CurrentEngine == "whisper_cpp") WhisperAlignSwitch.IsOn = on; else QwenAlignSwitch.IsOn = on;
            if (CurrentEngine != "whisper_cpp") RefreshQwenFormats();
            OnParamChanged();
        };
        _onlineTimingBox.ItemsSource = new List<ChoiceItem> { new("original", "保留在线字幕时间，直接输出"), new("qwen", "Qwen 重新生成时间，失败用原字幕") };
        _onlineTimingBox.SelectedIndex = 0;
        _onlineTimingBox.SelectionChanged += (_, _) => { if (!_timingSync) OnParamChanged(); };
        AutomationProperties.SetName(_alignTimingBox, "转录字幕时间");
        AutomationProperties.SetName(_onlineTimingBox, "在线字幕");
    }

    /// <summary>The box shows the setting of the engine that is selected now (also after the engine or the loaded values changed).</summary>
    private void SyncAlignTiming()
    {
        _timingSync = true;
        _alignTimingBox.SelectedIndex = (CurrentEngine == "whisper_cpp" ? WhisperAlignSwitch.IsOn : QwenAlignSwitch.IsOn) ? 1 : 0;
        _timingSync = false;
    }

    private void SelectOnlineTiming(string value)
    {
        _timingSync = true;
        _onlineTimingBox.SelectedIndex = value == "qwen" ? 1 : 0;
        _timingSync = false;
    }

    private void InitializeSettingsContent()
    {
        Root.Children.Remove(SettingsRoot);
        ParamBody.Content = null;
        ParamBody.Padding = new Thickness(16, 4, 16, 16);
        BuildTimingBoxes();
        BuildQtSettingsSections();
        SettingsSections.Children.Clear();
    }

    /// <summary>
    /// Takes a control out of the XAML layout so it can be placed in a settings route. FrameworkElement.Parent can be null for a control declared in the page's
    /// XAML while it is still a child of its panel (adding it elsewhere then fails with "already the child of another element"), so the layout is searched too.
    /// </summary>
    private void Detach(FrameworkElement control)
    {
        if (control.Parent is Panel panel) { panel.Children.Remove(control); return; }
        if (control.Parent is ContentControl host) { host.Content = null; return; }
        // SettingsSections is no longer under SettingsRoot once InitializeSettingsContent has emptied ParamBody.
        if (!DetachFrom(SettingsSections, control) && !DetachFrom(SettingsRoot, control) && Content is UIElement content) DetachFrom(content, control);
    }

    private static bool DetachFrom(UIElement node, UIElement control)
    {
        switch (node)
        {
            case Panel panel:
                if (panel.Children.Remove(control)) return true;
                foreach (var child in panel.Children) if (DetachFrom(child, control)) return true;
                return false;
            case ContentControl host:
                if (ReferenceEquals(host.Content, control)) { host.Content = null; return true; }
                return host.Content is UIElement hosted && DetachFrom(hosted, control);
            case Border border:
                if (ReferenceEquals(border.Child, control)) { border.Child = null; return true; }
                return border.Child is not null && DetachFrom(border.Child, control);
            default:
                return false;
        }
    }

    /// <summary>Detaches an existing control from the XAML layout and drops its header (the row or card around it carries the label).</summary>
    private T Plain<T>(T control, string name) where T : FrameworkElement
    {
        Detach(control);
        switch (control)
        {
            case ComboBox combo: combo.Header = null; break;
            case NumberBox number: number.Header = null; break;
            case TextBox text: text.Header = null; break;
            case ToggleSwitch toggle: toggle.Header = null; break;
        }
        AutomationProperties.SetName(control, name);
        return control;
    }

    private static StackPanel SettingsRoute(params FrameworkElement[] items)
    {
        var panel = new StackPanel { Spacing = 16, MaxWidth = 920, HorizontalAlignment = HorizontalAlignment.Left };
        foreach (var item in items) panel.Children.Add(item);
        return panel;
    }

    private static TextBlock Caption(string text) => new() { Text = text, VerticalAlignment = VerticalAlignment.Center, Style = (Style)Application.Current.Resources["VrfBodyTextStyle"] };

    /// <summary>A box of a Qt form row: left aligned, at most 360 wide (Qt: setMaximumWidth(360)).</summary>
    private T Boxed<T>(T control, string name, double width = 360) where T : FrameworkElement
    {
        Plain(control, name);
        control.HorizontalAlignment = HorizontalAlignment.Left;
        control.MinWidth = 0;
        control.Width = width;
        return control;
    }

    /// <summary>
    /// The seven speech routes in the shape of the Qt settings page (gui/pages/settings_page.py + whisper_transcribe_page.py): 转录引擎 is a label with its box and a
    /// component line; Whisper 识别 / Whisper 质量处理 / Qwen ASR / Qwen 对齐 / 自动导入 are form sections (a card of label-and-control rows; the ones Qt can fold have its
    /// "收起" button); 高级参数 are one section per parameter group. The controls are the page's own, moved here; nothing is duplicated - except what Qt shows twice
    /// (the mirror group "长音视频定位 · Qwen ASR"), whose editors always show the same value.
    /// </summary>
    private void BuildQtSettingsSections()
    {
        // 转录引擎
        var engine = Plain(EngineBox, "视频转录引擎");
        engine.MinWidth = 240;
        engine.MaxWidth = 360;
        engine.HorizontalAlignment = HorizontalAlignment.Left;
        Detach(ParamSummaryText);
        var footer = new Grid { ColumnSpacing = 12 };
        footer.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        footer.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        footer.Children.Add(_componentStatus);
        var componentButton = PageKit.Btn("组件管理", (_, _) => SettingsRouteRequested?.Invoke("components"));
        Grid.SetColumn(componentButton, 1);
        footer.Children.Add(componentButton);
        _settingsSections["speech-engine"] = SettingsRoute(PageKit.Row(Caption("视频转录引擎"), engine), footer);

        // Whisper 识别 (the group title repeats the route title and is not shown, as in Qt; the fold button stays)
        var modelBox = Plain(WhisperModelBox, "识别模型");
        modelBox.Width = 240;
        modelBox.PlaceholderText = "模型文件或已安装模型名；留空自动选择";
        var pickModel = PageKit.Btn("选择模型文件", OnPickModelClick);
        Detach(BackendHint);
        _settingsSections["speech-whisper"] = SettingsRoute(SettingLayout.FormSection("Whisper 识别与输出", new[]
        {
            SettingLayout.FormRow("识别模型", null, PageKit.Row(modelBox, pickModel)),
            SettingLayout.FormRow("识别语言", null, Boxed(WhisperLanguageBox, "识别语言")),
            SettingLayout.FormRow("输出格式", null, Boxed(WhisperFormatBox, "输出格式")),
            SettingLayout.FormRow("计算设备", "auto 优先 GPU，失败时回退 CPU", Boxed(BackendBox, "计算设备")),
            SettingLayout.FormRow("并行任务", null, Boxed(ParallelBox, "并行任务", 160)),
            SettingLayout.FormRow("英文转写", null, Plain(TranslateSwitch, "翻译为英文")),
            SettingLayout.FormRow("进度显示", null, _progressHost),
        }, showTitle: false, collapsible: true));

        // Whisper 质量处理: VAD / VAD 模型 / 时间戳 / SRT 文本
        var threshold = Plain(VadThresholdBox, "VAD 阈值");
        threshold.Width = 140;
        var vadLine = PageKit.Row(Plain(VadSwitch, "启用 VAD"), Caption("阈值:"), threshold);
        _settingsSections["speech-quality"] = SettingsRoute(SettingLayout.FormSection("质量处理", new[]
        {
            SettingLayout.FormRow("VAD:", null, vadLine),
            SettingLayout.FormRow("VAD 模型:", null, _vadModelHost),
            SettingLayout.FormRow("时间戳:", null, _repairHost),
            SettingLayout.FormRow("SRT 文本:", null, _srtTextHost),
        }, showTitle: false));

        // Whisper 高级参数: the note, one section per group, the reset button
        if (AdvancedSettings.Children.Count > 0) AdvancedSettings.Children.Clear();
        var note = PageKit.Muted("高级参数会随“保存设置”、“全部转录”或“转录选中”写入系统配置。不建议在不了解影响时修改诊断与输出类开关。");
        Detach(AdvancedHost);
        Detach(ResetAdvancedButton);
        ResetAdvancedButton.Content = "恢复高级参数默认值";
        _settingsSections["speech-advanced"] = SettingsRoute(note, AdvancedHost, ResetAdvancedButton);

        // Qwen ASR (a one-line input like Qt's LineEdit for the context)
        Detach(QwenAdvancedHost);
        var qwenContext = Plain(QwenContextBox, "识别上下文");
        qwenContext.AcceptsReturn = false;
        qwenContext.TextWrapping = TextWrapping.NoWrap;
        qwenContext.MinHeight = 0;
        qwenContext.MaxHeight = double.PositiveInfinity;
        qwenContext.Width = 280;
        qwenContext.HorizontalAlignment = HorizontalAlignment.Left;
        qwenContext.PlaceholderText = "可选识别上下文";
        _settingsSections["speech-qwen"] = SettingsRoute(
            PageKit.Muted("使用 CUDA / bfloat16，GPU 任务逐个执行"),
            SettingLayout.FormSection("Qwen ASR 参数", new[]
            {
                SettingLayout.FormRow("识别模型", "转录与长音视频定位共用", Boxed(QwenModelBox, "识别模型")),
                SettingLayout.FormRow("模型目录", null, _qwenDirHost),
                SettingLayout.FormRow("识别语言", null, Boxed(QwenLanguageBox, "识别语言")),
                SettingLayout.FormRow("识别上下文", null, qwenContext),
                SettingLayout.FormRow("输出格式", "有对齐输出时间字幕；无对齐输出 TXT / JSON", Boxed(QwenFormatBox, "输出格式")),
            }, showTitle: false, collapsible: true),
            QwenAdvancedHost);

        // Qwen 对齐: the alignment card, then the mirror group (rows are added when the host's parameter table is built, see BuildMirrorRows)
        Detach(AlignAdvancedHost);
        var track = Boxed(AudioTrackBox, "媒体音轨", 160);
        Boxed(_alignTimingBox, "转录字幕时间");
        Boxed(AlignerLanguageBox, "文本对齐语言");
        Boxed(_onlineTimingBox, "在线字幕");
        _settingsSections["speech-align"] = SettingsRoute(
            SettingLayout.FormSection("Qwen 对齐与字幕时间", new[]
            {
                SettingLayout.FormRow("转录字幕时间", "仅影响转录；文本任务始终使用 Qwen 对齐", _alignTimingBox),
                SettingLayout.FormRow("对齐模型目录", null, _alignDirHost),
                SettingLayout.FormRow("媒体音轨", null, track),
                SettingLayout.FormRow("文本对齐语言", "用于 Whisper 与文本对齐；ASR 语言独立", AlignerLanguageBox),
                SettingLayout.FormRow("在线字幕", "重新生成时间需要同时下载视频；只有字幕时直接输出。", _onlineTimingBox),
            }, showTitle: false, collapsible: true),
            SettingLayout.FormSection("长音视频定位 · Qwen ASR", new FrameworkElement[] { _mirrorBody }, showTitle: true, collapsible: true));

        // 自动导入: ONE card - folder, trigger / interval / switch, status, two check boxes (the second with its threshold in the same line), the note
        var folder = Plain(MonitorFolderBox, "监听文件夹");
        folder.PlaceholderText = "音视频文件夹（不含 SRT）";
        folder.HorizontalAlignment = HorizontalAlignment.Stretch;
        folder.Width = double.NaN;
        Detach(PickMonitorFolderButton);
        PickMonitorFolderButton.Content = "浏览...";
        Detach(MonitorToggleButton);
        MonitorToggleButton.Style = (Style)Application.Current.Resources["VrfAccentButtonStyle"];
        Detach(MonitorStatusText);
        var interval = Plain(MonitorIntervalBox, "扫描间隔");
        interval.Width = 140;
        var trigger = Plain(MonitorTriggerBox, "触发模式");
        trigger.MinWidth = 180;
        Detach(AutomationHost);
        MonitorStatusText.Style = (Style)Application.Current.Resources["VrfMutedTextStyle"];
        Plain(AutoTranslateSwitch, "转录完成后自动导入批量队列并翻译");
        var duplicateNote = PageKit.Muted("连续重复超过阈值时暂停该文件自动导入");
        var folderLine = new Grid { ColumnSpacing = 8 };
        folderLine.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        folderLine.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        folderLine.Children.Add(folder);
        Grid.SetColumn(PickMonitorFolderButton, 1);
        folderLine.Children.Add(PickMonitorFolderButton);
        var modeLine = new Grid { ColumnSpacing = 8 };
        modeLine.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        modeLine.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        modeLine.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        modeLine.Children.Add(PageKit.Row(Caption("触发模式:"), trigger, Caption("间隔:"), interval, Caption("s")));
        Grid.SetColumn(MonitorToggleButton, 2);
        modeLine.Children.Add(MonitorToggleButton);
        var automation = new StackPanel { Spacing = 10, Padding = new Thickness(0, 12, 0, 12) };
        foreach (var item in new FrameworkElement[] { folderLine, modeLine, MonitorStatusText, AutoTranslateSwitch, _duplicateHost, duplicateNote })
            automation.Children.Add(item);
        _settingsSections["speech-monitor"] = SettingsRoute(SettingLayout.FormSection("自动化设置", new FrameworkElement[] { automation }, showTitle: false));
    }

    /// <summary>
    /// Qt's second group on the alignment route, "长音视频定位 · Qwen ASR": the same values as the Qwen ASR route (model, model folder, context, batch size, token limit,
    /// target and maximum segment seconds) in a second set of editors. Both always show the same value; either writes it. Built once the host's parameter table is known.
    /// </summary>
    private void BuildMirrorRows()
    {
        if (_mirrorBody.Children.Count > 0) return;
        _qwenModelMirror.ItemsSource = QwenModelBox.ItemsSource;
        _qwenModelMirror.SelectedItem = QwenModelBox.SelectedItem;
        AutomationProperties.SetName(_qwenModelMirror, "定位模型");
        _qwenModelMirror.SelectionChanged += (_, _) =>
        {
            if (_mirrorGuard || _suppress || _qwenModelMirror.SelectedItem is not string model) return;
            _mirrorGuard = true;
            try { QwenModelBox.SelectedItem = model; }
            finally { _mirrorGuard = false; }
        };
        QwenModelBox.SelectionChanged += (_, _) =>
        {
            if (_mirrorGuard) return;
            _mirrorGuard = true;
            try { _qwenModelMirror.ItemsSource = QwenModelBox.ItemsSource; _qwenModelMirror.SelectedItem = QwenModelBox.SelectedItem; }
            finally { _mirrorGuard = false; }
        };
        AutomationProperties.SetName(_qwenContextMirror, "定位上下文");
        ToolTipService.SetToolTip(_qwenContextMirror, "可选；提供人名、术语或背景以辅助定位。");
        _qwenContextMirror.Text = QwenContextBox.Text;
        _qwenContextMirror.TextChanged += (_, _) =>
        {
            if (_mirrorGuard || QwenContextBox.Text == _qwenContextMirror.Text) return;
            _mirrorGuard = true;
            try { QwenContextBox.Text = _qwenContextMirror.Text; }
            finally { _mirrorGuard = false; }
        };
        QwenContextBox.TextChanged += (_, _) =>
        {
            if (_mirrorGuard || QwenContextBox.Text == _qwenContextMirror.Text) return;
            _mirrorGuard = true;
            try { _qwenContextMirror.Text = QwenContextBox.Text; }
            finally { _mirrorGuard = false; }
        };
        var rows = new List<FrameworkElement>
        {
            SettingLayout.FormRow("定位模型", "长音视频先定位原文；与 Qwen 转录共用", _qwenModelMirror),
        };
        void Add(string label, string? hint, FrameworkElement? editor) { if (editor is not null) rows.Add(SettingLayout.FormRow(label, hint, editor)); }
        Add("定位模型目录", "留空使用组件管理中已校验的模型。", _form.CreateMirror("qwen_model_directory"));
        rows.Add(SettingLayout.FormRow("定位上下文", null, _qwenContextMirror));
        Add("推理批大小", "0 使用官方默认；减小可降低显存占用。", _form.CreateMirror("qwen_max_batch"));
        Add("最大生成 token", "0 用默认 512；截断时细分失败片段", _form.CreateMirror("qwen_max_tokens"));
        Add("目标片段秒数", "与 Qwen 转录共用；默认 20 秒，上限 30 秒。", _form.CreateMirror("qwen_target_seconds"));
        Add("最大片段秒数", "与 Qwen 转录共用；普通窗口最多 30 秒。", _form.CreateMirror("qwen_max_seconds"));
        SettingLayout.HideFirstRule(rows[0]);
        foreach (var row in rows) _mirrorBody.Children.Add(row);
        _mirrorBody.Padding = new Thickness(0, 4, 0, 4);
    }

    private Panel? RelocatedEntryHost(string key) => key switch
    {
        "vad_model" => _vadModelHost,
        "print_progress" => _progressHost,
        "duplicate_warning_enabled" or "duplicate_warning_threshold" => _duplicateHost,
        "qwen_model_directory" => _qwenDirHost,
        "aligner_model_directory" => _alignDirHost,
        "repair_enabled" or "repair_min_duration_ms" or "repair_max_duration_ratio" => _repairHost,
        "remove_punctuation_only_cues" or "remove_trailing_period" => _srtTextHost,
        _ => null,
    };

    /// <summary>The route a refused parameter belongs to (a few table entries sit in another route than their group's).</summary>
    private string SettingsRouteForField(string key) => key switch
    {
        "vad_model" or "repair_enabled" or "repair_min_duration_ms" or "repair_max_duration_ratio" or "remove_punctuation_only_cues" or "remove_trailing_period" => "speech-quality",
        "print_progress" => "speech-whisper",
        _ => SettingsRouteForGroup(_form.GroupName(key)),
    };

    /// <summary>
    /// Returns this same Page, with one settings section as its content. The caller must first remove the page from its previous
    /// presenter. Keeping the Page itself preserves XamlRoot, dialog ownership, host subscriptions and pending parameter drafts.
    /// </summary>
    public UIElement GetSettingsContent(string route)
    {
        ActivateSettings(route);
        return this;
    }

    /// <summary>Idempotent when the settings presenter already holds this page.</summary>
    public void ActivateSettings(string route)
    {
        if (!_settingsSections.TryGetValue(route, out var section))
            throw new ArgumentOutOfRangeException(nameof(route), route, "未知的语音设置分组。");
        var changed = _settingsRoute != route || !_settingsActive;
        _settingsActive = true;
        _settingsRoute = route;
        // Clearing the old presenter before moving an element avoids WinUI's one-parent restriction.
        ParamBody.Content = null;
        ParamBody.Content = section;
        SettingsRoot.Visibility = Visibility.Visible;
        if (!ReferenceEquals(Content, SettingsRoot)) Content = SettingsRoot;
        if (changed) SettingsScroll.ChangeView(null, 0, null, disableAnimation: true);
        UpdateAvailability();
        if (changed && IsLoaded) _ = RefreshSpeechAsync();
    }

    /// <summary>Called before the settings presenter releases this page. It leaves all unsaved controls intact.</summary>
    public void DeactivateSettings() => _settingsActive = false;

    /// <summary>Called before the business navigator reattaches the same instance.</summary>
    public void ShowWorkspace()
    {
        _settingsActive = false;
        _settingsRoute = null;
        ParamBody.Content = null;
        if (!ReferenceEquals(Content, Root)) Content = Root;
        UpdateAvailability();
    }

    private Panel SettingsHostForGroup(string group) => group switch
    {
        AutomationGroup => AutomationHost,
        "Qwen 分段与高级参数" => QwenAdvancedHost,
        _ => AdvancedHost,
    };

    /// <summary>Groups whose entries go straight into the Qt-shaped row container of their route (no title or card of their own).</summary>
    private static readonly HashSet<string> BareGroups = new() { AutomationGroup };

    /// <summary>Groups shown as a folded section (Qt: "Qwen 分段与高级参数" starts collapsed).</summary>
    private static readonly HashSet<string> CollapsedGroups = new() { "Qwen 分段与高级参数" };

    private static string SettingsRouteForGroup(string? group) => group switch
    {
        AutomationGroup => "speech-monitor",
        "质量处理" => "speech-quality",
        "Qwen 分段与高级参数" => "speech-qwen",
        "Qwen 对齐模型" => "speech-align",
        _ => "speech-advanced",
    };

    /// <summary>The host's full schema stays intact; only the aligner model gets its own visual section.</summary>
    private static JsonElement SettingsParameterSpec(JsonElement parameters)
    {
        var specs = parameters.Items("advanced_spec").Select(spec =>
        {
            var values = spec.EnumerateObject().ToDictionary(property => property.Name, property => property.Value.Clone());
            if (spec.Str("key") == "aligner_model_directory") values["group"] = JsonSerializer.SerializeToElement("Qwen 对齐模型");
            return values;
        }).ToList();
        return JsonSerializer.SerializeToElement(specs);
    }

    private void RevealSettingsField(string route, string message, Action reveal)
    {
        if (_settingsActive) ActivateSettings(route);
        SettingsRouteRequested?.Invoke(route);
        // Navigation may attach the Page later in the same dispatcher cycle.
        DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, () =>
        {
            if (_settingsActive && _settingsRoute == route) reveal();
        });
        Say($"参数未保存：{message} 请在设置中的对应字段调整。", InfoBarSeverity.Warning);
    }
}
