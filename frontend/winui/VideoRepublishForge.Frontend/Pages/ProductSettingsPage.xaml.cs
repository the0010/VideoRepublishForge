using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Real settings, laid out like the Qt page. Left: the two-level navigation (<see cref="SettingsNavigation"/>; under 760 px it folds into a box in the content header), right: the title of the
/// chosen route directly above its setting groups (no surface around them; built the first time a route is opened). There is no save bar: as in Qt a change takes effect
/// at once - a choice or a switch is written right away, a typed value a moment after the last key (and when the box loses the focus), see <c>ProductSettingsPage.AutoSave.cs</c>.
/// App and translation settings go through the host's complete settings transaction (the host merges the change into the complete, normalized structure and writes all of it),
/// the API configuration through its own masked view; the host validates and answers, the page shows what it answered and keeps a value the host refused. The settings of the other
/// pages (speech, online video, submission, terms, components) are those pages' own instances, handed over (GetSettingsContent / the shared page) and released again when the route
/// changes - never a second copy of the controls. Like Qt, the speech routes have the "保存设置" button in the content header. A key is only ever typed in; it is never shown, and it is never in an event or a log.
/// </summary>
public sealed partial class ProductSettingsPage : Page
{
    private const string FirstRoute = "api";

    /// <summary>Categories and routes (D section 4.2). The first category is open at the start; the others open when a route in them is chosen.</summary>
    private static readonly (string Category, (string Key, string Title)[] Routes)[] Map =
    {
        ("翻译", new[] { ("api", "模型与接口"), ("translate", "翻译请求"), ("terms", "术语与专名"), ("postprocess", "排版与检查"), ("output", "导出") }),
        ("语音转字幕", new[] { ("speech-engine", "转录引擎"), ("speech-whisper", "Whisper 识别"), ("speech-quality", "Whisper 质量处理"), ("speech-advanced", "Whisper 高级参数"), ("speech-qwen", "Qwen ASR"), ("speech-align", "Qwen 对齐"), ("speech-monitor", "自动导入") }),
        ("在线视频与投稿", new[] { ("online", "在线视频下载"), ("submission-account", "B 站账号"), ("submission-template", "投稿模板与标签组"), ("submission-recommend", "投稿推荐") }),
        ("应用", new[] { ("components", "工具与组件"), ("appearance", "外观"), ("appearance-material", "背景与材质") }),
    };

    private readonly SettingsNavigation _nav = new();
    private readonly Dictionary<string, Func<FrameworkElement>> _builders = new();
    private readonly Dictionary<string, FrameworkElement> _built = new();
    private readonly TextBlock _contentTitle = new() { Style = (Style)Application.Current.Resources["VrfDocTitleStyle"], VerticalAlignment = VerticalAlignment.Center };
    private readonly ComboBox _routeBox = new() { MinWidth = 200, HorizontalAlignment = HorizontalAlignment.Right, Visibility = Visibility.Collapsed };
    private readonly ProgressRing _working = new() { Width = 16, Height = 16, IsActive = false, Visibility = Visibility.Collapsed };
    private readonly TextBlock _workingText = new() { Style = (Style)Application.Current.Resources["VrfMutedTextStyle"], VerticalAlignment = VerticalAlignment.Center };
    private readonly ScrollViewer _scroll = new() { VerticalScrollBarVisibility = ScrollBarVisibility.Auto, HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled, HorizontalScrollMode = ScrollMode.Disabled };
    private readonly Button _speechSave = new() { Content = "保存设置", Visibility = Visibility.Collapsed, VerticalAlignment = VerticalAlignment.Center };
    private readonly ContentControl _embeddedHost = new() { HorizontalContentAlignment = HorizontalAlignment.Stretch, VerticalContentAlignment = VerticalAlignment.Stretch };
    private readonly Grid _body = new() { ColumnSpacing = 12 };
    private readonly Border _navHost;
    private readonly List<(string Key, string Label)> _routeLabels = new();
    private string _route = FirstRoute;
    private bool _routeSync;
    private bool _compact;
    private bool? _compactApplied;
    private bool _hooked;
    private bool _loaded;
    private bool _loading;
    private bool _busy;
    private long _settingsRevision;
    private long _apiRevision;

    public ProductSettingsPage()
    {
        InitializeComponent();
        NavigationCacheMode = Microsoft.UI.Xaml.Navigation.NavigationCacheMode.Required;
        CreateFields();
        RegisterRoutes();

        foreach (var (category, routes) in Map)
            foreach (var (key, title) in routes) _routeLabels.Add((key, $"{category} › {title}"));
        foreach (var (_, label) in _routeLabels) _routeBox.Items.Add(label);
        AutomationProperties.SetName(_routeBox, "设置类别");
        _routeBox.SelectionChanged += (_, _) =>
        {
            if (_routeSync || _routeBox.SelectedIndex < 0) return;
            _nav.SelectRoute(_routeLabels[_routeBox.SelectedIndex].Key);
        };
        _nav.Build(Map.Select(entry => (entry.Category, entry.Routes.Select(route => (route.Key, route.Title)))), openCategoryOnly: Map[0].Category);
        _nav.RouteChanged += ShowRoute;
        AutomationProperties.SetName(_nav, "设置类别");

        _navHost = new Border { Style = (Style)Application.Current.Resources["VrfPaneStyle"], Child = _nav, Padding = new Thickness(6, 4, 2, 4) };
        _body.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength((double)Application.Current.Resources["VrfSettingsNavWidth"]) });
        _body.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        Grid.SetColumn(_navHost, 0);

        var head = new Grid { Padding = new Thickness(16, 12, 16, 4), ColumnSpacing = 10 };
        head.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        head.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        head.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        head.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        head.Children.Add(_contentTitle);
        var working = new Grid { ColumnSpacing = 6, VerticalAlignment = VerticalAlignment.Center };
        working.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        working.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        working.Children.Add(_working);
        Grid.SetColumn(_workingText, 1);
        working.Children.Add(_workingText);
        Grid.SetColumn(working, 1);
        head.Children.Add(working);
        Grid.SetColumn(_routeBox, 2);
        head.Children.Add(_routeBox);
        _speechSave.Style = (Style)Application.Current.Resources["VrfAccentButtonStyle"];
        Grid.SetColumn(_speechSave, 3);
        head.Children.Add(_speechSave);
        _speechSave.Click += async (_, _) => await SaveSpeechNowAsync();
        AutomationProperties.SetHeadingLevel(_contentTitle, Microsoft.UI.Xaml.Automation.Peers.AutomationHeadingLevel.Level1);

        var contentGrid = new Grid();
        contentGrid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        contentGrid.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
        contentGrid.Children.Add(head);
        Grid.SetRow(_scroll, 1);
        contentGrid.Children.Add(_scroll);
        Grid.SetRow(_embeddedHost, 1);
        contentGrid.Children.Add(_embeddedHost);
        var surface = new Border { Padding = new Thickness(0), Child = contentGrid };
        Grid.SetColumn(surface, 1);
        _body.Children.Add(_navHost);
        _body.Children.Add(surface);
        _body.SizeChanged += (_, e) => ApplyCompact(e.NewSize.Width);

        var root = new Grid { Margin = (Thickness)Application.Current.Resources["VrfPageMargin"], RowSpacing = 8 };
        root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        root.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
        root.Children.Add(PageKit.Header("设置", "",
            help: "左侧选类别，右侧修改；修改会立即生效并保存。语音、在线视频、投稿、组件和术语设置都按左侧类别集中显示。API 密钥只能替换或清除，不会显示。"));
        Grid.SetRow(_body, 1);
        root.Children.Add(_body);
        Content = root;

        KeyboardMap.Bind(this, "settings", "next-route", KeyChords.NextRoute, () => StepRoute(1));
        KeyboardMap.Bind(this, "settings", "previous-route", KeyChords.PreviousRoute, () => StepRoute(-1));
        HostSettings.Saved += OnSettingsSavedElsewhere;
        PendingSaves.Register(FlushAsync);
        SetEnabled(false);
        _nav.SelectRoute(FirstRoute);

        Loaded += async (_, _) =>
        {
            Appearance.Changed -= RefreshAppearanceStatus;
            Appearance.Changed += RefreshAppearanceStatus;
            if (App.Bridge is null || App.BridgeBootstrap is null) return;
            App.Bridge.Disconnected -= OnDisconnected;
            App.Bridge.Disconnected += OnDisconnected;
            if (!_hooked) { App.Bridge.EventReceived += OnHostEvent; _hooked = true; }
            // Other pages (terms) change settings too: reload when entering, unless a change of this page is still waiting to be written.
            if (!_loaded || (UnsavedCount() == 0 && !_saving)) await ReloadAsync();
            await RefreshToolsAsync();
            PreviewAppearance();
        };
        Unloaded += (_, _) =>
        {
            ReleaseEmbeddedPage();
            Appearance.Changed -= RefreshAppearanceStatus;
            _ = LeaveAsync();
            if (App.Bridge is null) return;
            App.Bridge.Disconnected -= OnDisconnected;
            App.Bridge.EventReceived -= OnHostEvent;
            _hooked = false;
        };
    }

    // ---- navigation ---------------------------------------------------------------------------------------------------------------

    private void ShowRoute(string key)
    {
        ReleaseEmbeddedPage();
        _route = key;
        var embedded = IsEmbeddedRoute(key);
        _scroll.Visibility = embedded ? Visibility.Collapsed : Visibility.Visible;
        _embeddedHost.Visibility = embedded ? Visibility.Visible : Visibility.Collapsed;
        _speechSave.Visibility = key.StartsWith("speech-") ? Visibility.Visible : Visibility.Collapsed;
        if (embedded) ResumeEmbeddedPage();
        else if (!_built.TryGetValue(key, out var frame))
        {
            // As wide as the area up to the settings width, from the left edge (a Stretch panel with a MaxWidth would be centred).
            var grid = new Grid { Padding = new Thickness(16, 4, 16, 16) };
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star), MaxWidth = (double)Application.Current.Resources["VrfSettingsMaxWidth"] });
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            grid.Children.Add(_builders[key]());
            frame = grid;
            _built[key] = frame;
        }
        _contentTitle.Text = Map.SelectMany(entry => entry.Routes).First(route => route.Key == key).Title;
        if (!embedded) _scroll.Content = _built[key];
        _scroll.ChangeView(0, 0, null, disableAnimation: true);   // a new route starts at its top
        _routeSync = true;
        _routeBox.SelectedIndex = _routeLabels.FindIndex(entry => entry.Key == key);
        _routeSync = false;
    }

    public void SelectRoute(string route) => _nav.SelectRoute(route == "speech" ? "speech-engine" : route == "submission" ? "submission-account" : route);

    private static bool IsEmbeddedRoute(string key) => key.StartsWith("speech-") || key.StartsWith("submission-") || key is "terms" or "components" or "online";

    /// <summary>Marks a route in the list as holding unsaved edits that live outside this page's own fields (the terms drafts).</summary>
    public void MarkRoute(string route, bool unsaved) => _nav.MarkRoute(route, unsaved);

    public void ReleaseEmbeddedPage() => _embeddedHost.Content = null;

    public void ResumeEmbeddedPage()
    {
        if (!IsEmbeddedRoute(_route) || App.MainWindow is not { } window) return;
        _embeddedHost.Content = null;
        _embeddedHost.Content = _route switch
        {
            "terms" => window.SharedPage<TermsPage>(),
            "components" => window.SharedPage<ComponentsPage>(),
            "online" => window.SharedPage<OnlinePage>().GetSettingsContent(),
            _ when _route.StartsWith("speech-") => window.SharedPage<SpeechPage>().GetSettingsContent(_route),
            _ => window.SharedPage<SubmissionPage>().GetSettingsContent(_route),
        };
    }

    /// <summary>Under the compact width the list gives its room to the content and a box in the content header chooses the route.</summary>
    private void ApplyCompact(double width)
    {
        var compact = LayoutMath.SettingsNavCompact(width);
        if (_compactApplied == compact) return;
        _compactApplied = compact;
        _compact = compact;
        _navHost.Visibility = compact ? Visibility.Collapsed : Visibility.Visible;
        _routeBox.Visibility = compact ? Visibility.Visible : Visibility.Collapsed;
        _body.ColumnDefinitions[0].Width = compact ? new GridLength(0) : new GridLength((double)Application.Current.Resources["VrfSettingsNavWidth"]);
        _body.ColumnSpacing = compact ? 0 : 12;
    }

    /// <summary>Ctrl+PageDown / Ctrl+PageUp: the next or previous route; a control in the content that had the focus hands it to the list (the control it was on is hidden now).</summary>
    private void StepRoute(int step)
    {
        var hadContentFocus = XamlRoot is not null && FocusManager.GetFocusedElement(XamlRoot) is DependencyObject focused && IsInContent(focused);
        if (_nav.MoveRoute(step) && hadContentFocus && !_compact) _nav.FocusList();
    }

    private bool IsInContent(DependencyObject element)
    {
        for (var node = element; node is not null; node = Microsoft.UI.Xaml.Media.VisualTreeHelper.GetParent(node))
            if (ReferenceEquals(node, _scroll)) return true;
        return false;
    }

    // ---- state of the page -----------------------------------------------------------------------------------------------------------

    private int UnsavedCount() =>
        _settingFields.Concat(_apiFields).Count(field => field.Changed) + (_apiKey.Changed ? 1 : 0) + (_backupKey.Changed ? 1 : 0);

    private bool ApiDirty() => _apiFields.Any(field => field.Changed) || _apiKey.Changed || _backupKey.Changed;

    private void SetBusy(bool busy, string text = "")
    {
        _busy = busy;
        _working.IsActive = busy;
        _working.Visibility = busy ? Visibility.Visible : Visibility.Collapsed;
        _workingText.Text = busy ? text : string.Empty;
    }

    private void SetEnabled(bool enabled)
    {
        foreach (var field in _settingFields.Concat(_apiFields)) field.SetEnabled(enabled);
        _apiKey.SetEnabled(enabled);
        _backupKey.SetEnabled(enabled);
        _speechSave.IsEnabled = enabled;
        if (enabled) ApplyApiRules(animate: false);
        UpdateCheckButtons();
    }

    private void OnDisconnected(string reason) => DispatcherQueue.TryEnqueue(() =>
    {
        PageKit.Notify("settings.error", reason, InfoBarSeverity.Error);
        SetEnabled(false);
    });

    /// <summary>
    /// Another page saved a setting (the theme switch of the navigation, the terms page, the translation page): the new revision is the one to send from now on,
    /// untouched fields show the saved values, and a draft stays a draft but is measured against the new saved value.
    /// </summary>
    private void OnSettingsSavedElsewhere(JsonElement settings, long revision)
    {
        if (!_loaded) return;
        _settingsRevision = revision;
        _loading = true;
        try
        {
            foreach (var field in _settingFields)
            {
                if (field.Changed) field.Rebase(settings);
                else field.Load(settings);
            }
            PrototypeSettings.ReduceMotion = settings.Bool("reduce_motion");
        }
        finally { _loading = false; }
        UpdateCheckButtons();
    }

    private static string ThemeName(string key) => key switch { "dark" => "深色", "auto" => "跟随系统", _ => "浅色" };

    // ---- load and save -----------------------------------------------------------------------------------------------------------------

    private JsonElement _lastSettings;
    private JsonElement _lastConfig;

    private async Task ReloadAsync()
    {
        if (_busy) return;
        SetBusy(true, "正在读取设置…");
        SetEnabled(false);
        _loading = true;
        try
        {
            await App.BridgeBootstrap!;
            var settings = await App.Bridge!.RequestAsync("settings.get", new { });
            var api = await App.Bridge.RequestAsync("api.get", new { });
            _settingsRevision = settings.Int("revision");
            _apiRevision = api.Int("revision");
            var providers = api.Items("providers");
            _providerDefaults = providers.ToDictionary(item => item.Str("name"), item => (item.Str("base_url"), item.Str("model")));
            _providerKinds = providers.ToDictionary(item => item.Str("name"), item => KindOf(item));
            var choices = providers.Select(item => (item.Str("name"), item.Str("name"))).ToList();
            _loaded = false;
            _provider.ReplaceChoices(choices);
            _backupProvider.ReplaceChoices(new[] { ("", "（沿用主服务商）") }.Concat(choices));
            _lastSettings = settings.Obj("settings").Clone();
            foreach (var field in _settingFields) field.Load(settings.Obj("settings"));
            PrototypeSettings.ReduceMotion = settings.Obj("settings").Bool("reduce_motion");
            _lastConfig = api.Obj("config").Clone();
            foreach (var field in _apiFields) field.Load(api.Obj("config"));
            _apiKey.Load(api.Obj("secrets"));
            _backupKey.Load(api.Obj("secrets"));
            if (App.MainWindow is { } window) Appearance.Apply(window, settings.Obj("settings"));
            RememberSavedAppearance(settings.Obj("settings"));
            await AfterReloadAsync(settings);
            _loaded = true;
        }
        catch (Exception ex) { PageKit.Notify("settings.error", $"设置读取失败：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
        finally
        {
            _loading = false;
            SetBusy(false);
            SetEnabled(App.Bridge?.IsConnected == true && _loaded);
        }
    }
}
