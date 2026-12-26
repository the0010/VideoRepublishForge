using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Appearance (routes "外观" and "背景与材质"): the theme, the scheme, the accent colour (swatches and a colour picker), bold text, the background image or Acrylic and
/// the layer opacities. As in Qt a change shows in this window at once and is written right after (see <c>ProductSettingsPage.AutoSave.cs</c>); the host validates
/// and saves every value; the window applies them through <see cref="Appearance"/>.
/// </summary>
public sealed partial class ProductSettingsPage
{
    private ChoiceField _theme = null!;
    private DictionaryField _dictionaryField = null!;
    private readonly ComboBox _scheme = new() { MinWidth = 220 };
    private readonly TextBlock _backgroundStatus = new() { TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true };
    private List<AppearancePreset> _appearancePresets = new();
    private bool _schemeBusy;
    private ToggleField _background = null!;
    private AccentField _accent = null!;
    private TextField _imagePath = null!;
    private OpacityField _backgroundOpacity = null!;
    private OpacityField _surfaceOpacity = null!;
    private OpacityField _controlOpacity = null!;
    private IntField _popupOpacity = null!;
    private readonly ComboBox _accentPreset = new() { MinWidth = 200 };
    private List<(string Name, string Color)> _accentChoices = new();
    private bool _accentSync;
    private FrameworkElement _schemeCard = null!;
    private FrameworkElement _statusCard = null!;
    private FrameworkElement _transparencyCard = null!;
    private IntField _backgroundBlur = null!;
    private IntField _popupBlur = null!;
    private ChoiceField _backgroundMode = null!;
    private readonly List<SettingField> _appearanceFields = new();
    private JsonElement _appearanceBase;
    private bool _appearanceDraftActive;
    private Microsoft.UI.Dispatching.DispatcherQueueTimer? _appearancePreviewTimer;

    private void CreateAppearanceFields()
    {
        _background = Set(new ToggleField("window_background_enabled", "背景效果", WindowTransparencyHint, "开启", "关闭") { Icon = "Brightness" });
        _backgroundMode = Set(new ChoiceField("winui_background_mode", "背景样式", new[]
            { ("legacy", "默认（有图片用图片，否则 Acrylic）"), ("image", "图片"), ("mica", "Mica"), ("acrylic", "Acrylic") }) { Icon = "Photo" });
        _imagePath = Set(new TextField("window_background_image_path", "窗口背景图片", "未选择图片（只保存原文件绝对路径）") { Icon = "Photo" });
        _backgroundOpacity = Set(new OpacityField("window_background_opacity", "背景不透明度", "数值越小背景越明显；输入后按回车生效",
            (0, "0%（无遮罩）"), (25, "25%"), (50, "50%（默认）"), (70, "70%"), (85, "85%"), (100, "100%（纯色）"), (null, "自定义")) { Icon = "Brightness" });
        _surfaceOpacity = Set(new OpacityField("window_surface_opacity", "前景不透明度", "导航、内容卡片与表格的底色",
            (0, "0%（全透明）"), (25, "25%"), (50, "50%"), (70, "70%（默认）"), (85, "85%"), (90, "90%"), (100, "100%（不透明）"), (null, "自定义")) { Icon = "Brightness" });
        _controlOpacity = Set(new OpacityField("window_control_opacity", "控件与标签栏不透明度", "输入框、按钮、页面标题与标签，以及导航和列表选中项的底色",
            (0, "0%（全透明）"), (25, "25%"), (50, "50%"), (70, "70%（默认）"), (85, "85%"), (100, "100%（不透明）"), (null, "自定义")) { Icon = "Brightness" });
        _popupOpacity = Set(new IntField("window_popup_opacity", "底色", 0, 100, null, "%"));
        _backgroundBlur = Set(new IntField("window_background_blur_radius", "图片毛玻璃", 0, 64, "仅作用于背景图片；0 为关闭", "px") { Icon = "Photo" });
        _popupBlur = Set(new IntField("window_popup_blur_radius", "模糊", 0, 64, null, "px"));
        _accent = Set(new AccentField("accent_color", "强调色") { Icon = "Brightness" });
        var bold = Set(new ToggleField("font_bold", "字体加粗", "不影响导出的字幕", "开启", "关闭") { Icon = "Font" });

        CreateQuickCycleFields();

        _appearanceFields.AddRange(new SettingField[]
        {
            _theme, Lookup("reduce_motion"), _background, _backgroundMode, _imagePath, _backgroundOpacity, _surfaceOpacity, _controlOpacity, _popupOpacity,
            _backgroundBlur, _popupBlur, _accent, bold,
        });
        foreach (var field in _appearanceFields) field.Edited += OnAppearanceEdited;

        _scheme.Items.Add("专注阅读");
        _scheme.SelectionChanged += OnSchemeChanged;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_scheme, "外观方案");
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_accentPreset, "配色预设");
        _accentPreset.Items.Add("自定义");
        _accentPreset.SelectedIndex = 0;
        _accentPreset.SelectionChanged += OnAccentPresetChosen;
        _accent.Edited += SyncAccentPreset;
        _backgroundStatus.Style = (Style)Application.Current.Resources["VrfBodyTextStyle"];
    }

    private const string WindowTransparencyHint = "图片、Mica 或 Acrylic；关闭后保留细调值";
    private const string BackgroundImageHint = "原位读取，不复制；“默认”和“图片”样式下显示";
    private const string FocusSchemeHint = "纯色背景，适合长时间翻译与校对。";

    private async Task PickBackgroundImageAsync()
    {
        var picked = await HostUi.PickFileAsync(".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif", ".tif", ".tiff");
        if (picked is null) return;
        _imagePath.SetText(picked);
        _backgroundMode.Value = "image";
    }

    /// <summary>外观方案 / 当前背景 · 主题 · 翻译预览表, like the Qt page (the first heading is not the route title, so it stays).</summary>
    private FrameworkElement BuildAppearanceRoute()
    {
        _schemeCard = SettingLayout.Row("外观方案", FocusSchemeHint, _scheme, "Brightness");
        _statusCard = SettingLayout.Row("当前背景", Appearance.Status, PageKit.Btn("选择图片…", async (_, _) => await PickBackgroundImageAsync()), "Photo");
        DetectScheme();
        RefreshAppearanceStatus();
        return Page(
            SettingLayout.Section("外观方案", "", new[] { _schemeCard, _statusCard }),
            SettingLayout.Section("主题", "", new[]
            {
                SettingLayout.Row(_theme),
                SettingLayout.Row("配色预设", "", _accentPreset, "Brightness"),
                SettingLayout.Row(_accent),
                R("font_bold"),
                R("reduce_motion"),
            }),
            _quickCycleSection,
            SettingLayout.Section("翻译预览表", "", new[] { R("preview_visible_lines"), R("preview_font_size") }));
    }

    /// <summary>背景与材质 (the heading repeats the route title and is left out, as in Qt): seven cards in the Qt order.</summary>
    private FrameworkElement BuildMaterialRoute()
    {
        _transparencyCard = R("window_background_enabled");
        var popup = PageKit.Row(LabelledField("模糊", _popupBlur.Editor), LabelledField("底色", _popupOpacity.Editor));
        var imageButtons = PageKit.Row(
            PageKit.Btn("选择图片…", async (_, _) => await PickBackgroundImageAsync(), icon: "OpenFile"),
            PageKit.Btn("重新读取", (_, _) => { if (App.MainWindow is { } window) Appearance.Reload(window); PreviewAppearance(); }, icon: "Refresh"),
            PageKit.Btn("清除", (_, _) => _imagePath.SetText(string.Empty), icon: "Cancel"));
        if (_imagePath.Editor is TextBox pathBox) { pathBox.IsReadOnly = true; pathBox.MaxWidth = 480; }
        var imageEditor = new StackPanel { Spacing = 8, MaxWidth = 480, HorizontalAlignment = HorizontalAlignment.Left, Children = { _imagePath.Editor, imageButtons } };
        RefreshAppearanceStatus();
        // Grouped by purpose; rows that do nothing in the current state are hidden (UpdateMaterialRows).
        _modeRows = new[] { R("winui_background_mode"), R("window_background_opacity"), R("window_surface_opacity"), R("window_control_opacity") };
        _imageRows = new[] { SettingLayout.Block("窗口背景图片", BackgroundImageHint, imageEditor, "Photo"), R("window_background_blur_radius") };
        _background.Edited += UpdateMaterialRows;
        _backgroundMode.Edited += UpdateMaterialRows;
        UpdateMaterialRows();
        return Page(
            WithoutHeading(SettingLayout.Section("背景", "", new[] { _transparencyCard, _modeRows[0], _imageRows[0], _imageRows[1] })),
            SettingLayout.Section("不透明度", "", new[] { _modeRows[1], _modeRows[2], _modeRows[3] }),
            SettingLayout.Section("弹出菜单", "", new[] { SettingLayout.Row("毛玻璃与底色", "模糊 0 px 为关闭", popup, "Photo") }));
    }

    private FrameworkElement[] _modeRows = Array.Empty<FrameworkElement>();
    private FrameworkElement[] _imageRows = Array.Empty<FrameworkElement>();

    /// <summary>With the background effect off only the switch stays; with Mica/Acrylic the picture rows are hidden (the picture and its tuning are kept).</summary>
    private void UpdateMaterialRows()
    {
        var on = CurrentOn(_background);
        var showImage = on && _backgroundMode.Value is "legacy" or "image" or "";
        foreach (var row in _modeRows) row.Visibility = on ? Visibility.Visible : Visibility.Collapsed;
        foreach (var row in _imageRows) row.Visibility = showImage ? Visibility.Visible : Visibility.Collapsed;
    }

    private static FrameworkElement LabelledField(string label, FrameworkElement editor) =>
        PageKit.Row(new TextBlock { Text = label, VerticalAlignment = VerticalAlignment.Center, Style = (Style)Application.Current.Resources["VrfBodyTextStyle"] }, editor);

    private void OnAccentPresetChosen(object sender, SelectionChangedEventArgs e)
    {
        if (_accentSync || _accentPreset.SelectedIndex <= 0 || _accentPreset.SelectedIndex > _accentChoices.Count) return;
        _accent.SetText(_accentChoices[_accentPreset.SelectedIndex - 1].Color);
    }

    /// <summary>The preset box follows the accent colour: the matching preset, or "自定义".</summary>
    private void SyncAccentPreset()
    {
        var index = _accentChoices.FindIndex(item => string.Equals(item.Color, _accent.HexText, StringComparison.OrdinalIgnoreCase));
        _accentSync = true;
        _accentPreset.SelectedIndex = index + 1;
        _accentSync = false;
    }

    // ---- loading ------------------------------------------------------------------------------------------------------------------------
    private async Task AfterReloadAsync(JsonElement settingsRoot)
    {
        _quickCycleSection.Visibility = _lastSettings.TryGetProperty("winui_quick_theme_dark", out _) ? Visibility.Visible : Visibility.Collapsed;
        _appearancePresets = settingsRoot.Items("appearance_presets").Select(item =>
            new AppearancePreset(item.Str("key"), item.Str("title"), item.Str("description"),
                (int)item.Int("background_opacity"), (int)item.Int("surface_opacity"), (int)item.Int("blur_radius"))).ToList();
        _accentChoices = settingsRoot.Items("accent_presets").Select(item => (item.Str("name"), item.Str("color"))).ToList();
        _accent.SetPresets(_accentChoices);
        _accentSync = true;
        _accentPreset.Items.Clear();
        _accentPreset.Items.Add("自定义");
        foreach (var (name, _) in _accentChoices) _accentPreset.Items.Add(name);
        _accentSync = false;
        SyncAccentPreset();
        _schemeBusy = true;
        _scheme.Items.Clear();
        _scheme.Items.Add("专注阅读");
        foreach (var preset in _appearancePresets) _scheme.Items.Add(preset.Title);
        _scheme.Items.Add("自定义");
        _schemeBusy = false;
        DetectScheme();
        _backgroundStatus.Text = Appearance.Status;
        try
        {
            var state = await App.Bridge!.RequestAsync("subtitles.dictionaries", new { });
            _dictionaryField.SetInstalled(state.Items("installed").Select(item => item.Str("id")).ToList());
        }
        catch (Exception) { /* the list is optional; the saved selection stays */ }
        UpdateEffortChoices();
        ApplyApiRules(animate: false);
        UpdateMaterialRows();
    }

    // ---- scheme ----------------------------------------------------------------------------------------------------------------------------
    private int CurrentInt(SettingField field) { field.TryCollect(out var value); return value is long number ? (int)number : 0; }
    private bool CurrentOn(ToggleField field) => field.IsOn;

    private void RememberSavedAppearance(JsonElement settings)
    {
        _appearanceBase = settings.Clone();
        _appearanceDraftActive = false;
        RefreshAppearanceStatus();
    }

    private void RefreshAppearanceStatus() => DispatcherQueue.TryEnqueue(() =>
    {
        var status = Appearance.Status;
        _backgroundStatus.Text = status;
        // Like Qt, the cards carry the live state: 当前背景 states what is in effect, 背景效果 appends it under its fixed hint.
        if (_statusCard is not null) SettingLayout.SetHelp(_statusCard, status);
        if (_transparencyCard is not null) SettingLayout.SetHelp(_transparencyCard, WindowTransparencyHint + "\n" + status);
    });

    private void OnAppearanceEdited()
    {
        if (_loading || _schemeBusy) return;
        DetectScheme();
        ScheduleAppearancePreview();
    }

    private void ScheduleAppearancePreview()
    {
        if (!_loaded || _busy || _schemeBusy || !IsLoaded) return;
        _appearancePreviewTimer ??= DispatcherQueue.CreateTimer();
        _appearancePreviewTimer.Interval = TimeSpan.FromMilliseconds(120);
        _appearancePreviewTimer.IsRepeating = false;
        _appearancePreviewTimer.Tick -= OnAppearancePreviewTick;
        _appearancePreviewTimer.Tick += OnAppearancePreviewTick;
        _appearancePreviewTimer.Start();
    }

    private void OnAppearancePreviewTick(Microsoft.UI.Dispatching.DispatcherQueueTimer sender, object args) => PreviewAppearance();

    /// <summary>Shows the draft in this window without writing anything: the saved settings with the changed appearance fields on top.</summary>
    private void PreviewAppearance()
    {
        if (!_loaded || _busy || !IsLoaded || _appearanceBase.ValueKind != JsonValueKind.Object || App.MainWindow is not { } window) return;
        var baseline = Appearance.SavedSettings;
        if (baseline.ValueKind != JsonValueKind.Object) baseline = _appearanceBase;
        var values = JsonSerializer.Deserialize<Dictionary<string, object?>>(baseline.GetRawText())!;
        foreach (var field in _appearanceFields)
            if (field.TryCollect(out var value)) values[field.Key] = value;
        _appearanceDraftActive = _appearanceFields.Any(field => field.Changed);
        Appearance.Preview(window, JsonSerializer.SerializeToElement(values));
        RefreshAppearanceStatus();
    }

    /// <summary>Leaving the page: the window goes back to the saved appearance; the draft stays in the fields.</summary>
    private void EndAppearancePreview()
    {
        _appearancePreviewTimer?.Stop();
        _appearanceDraftActive = false;
        if (App.MainWindow is { } window) Appearance.RestoreSaved(window);
    }

    private void DetectScheme()
    {
        if (_schemeBusy || _appearancePresets.Count == 0) return;
        var imageActive = _imagePath.Text.Trim().Length > 0;
        var key = AppearanceMath.DetectScheme(CurrentOn(_background), CurrentInt(_backgroundOpacity), CurrentInt(_surfaceOpacity),
            CurrentInt(_controlOpacity), CurrentInt(_backgroundBlur), imageActive, _appearancePresets);
        var index = key == "focus" ? 0 : key == "custom" ? _scheme.Items.Count - 1 : 1 + _appearancePresets.FindIndex(item => item.Key == key);
        _schemeBusy = true;
        _scheme.SelectedIndex = index;
        _schemeBusy = false;
        if (_schemeCard is not null)
            SettingLayout.SetHelp(_schemeCard, key == "focus" ? FocusSchemeHint : key == "custom" ? "按细调值组合的自定义方案。" : _appearancePresets.FirstOrDefault(item => item.Key == key)?.Description ?? string.Empty);
    }

    private async void OnSchemeChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_schemeBusy || _appearancePresets.Count == 0 || _scheme.SelectedIndex < 0) return;
        var index = _scheme.SelectedIndex;
        if (index == _scheme.Items.Count - 1) return; // custom: keep the current values
        if (index == 0) { _background.SetOn(false); ScheduleAppearancePreview(); return; }
        var preset = _appearancePresets[index - 1];
        if (preset.Key == "image" && _imagePath.Text.Trim().Length == 0)
        {
            var picked = await HostUi.PickFileAsync(".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif", ".tif", ".tiff");
            if (picked is null) { DetectScheme(); return; }
            _imagePath.SetText(picked);
            _backgroundMode.Value = "image";
        }
        _schemeBusy = true;
        _background.SetOn(true);
        _backgroundOpacity.SetValue(preset.BackgroundOpacity);
        _surfaceOpacity.SetValue(preset.SurfaceOpacity);
        _controlOpacity.SetValue(100);
        _backgroundBlur.SetValue(preset.BlurRadius);
        _schemeBusy = false;
        ScheduleAppearancePreview();
        PageKit.Notify("settings.scheme", $"已应用“{preset.Title}”：{preset.Description}", InfoBarSeverity.Informational);
    }
}
