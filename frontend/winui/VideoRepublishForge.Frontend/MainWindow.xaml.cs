using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media.Animation;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.Pages;
using Microsoft.UI.Windowing;

namespace VideoRepublishForge.Frontend;

public sealed partial class MainWindow : Window
{
    private bool _closeAllowed;
    private bool _closePending;
    private HostWorkspacePage? _hostWorkspace;
    private TranslationWorkspacePage? _translationWorkspace;
    private TermsPage? _termsPage;
    private readonly Dictionary<Type, Page> _realPages = new();
    private bool _themeBusy;
    private bool _shellHooked;

    /// <summary>The five pages of Ctrl+1 ... Ctrl+5, in navigation order: the four workflow pages, then Settings (terms and components are routes inside Settings).</summary>
    private static readonly string[] PageTags = { "translation", "speech", "online", "submission", "settings" };

    private const string ProductTitle = "VideoRepublishForge";
    private const string SyntheticTitleSuffix = "（合成数据）";

    /// <summary>The global notice stack (InfoBars over the content, last notices on demand). Safe to post from any thread.</summary>
    public Controls.NoticeHost Notifier => Notices;

    /// <summary>True when connected to the production host (real data), false for the P1 prototype or synthetic host.</summary>
    private static bool RealHost => App.Bridge is not null && !App.Bridge.HostSynthetic;

    public MainWindow()
    {
        InitializeComponent();
        // The XAML title is the product name. Without a host bridge this is the in-process synthetic prototype and says so;
        // with a bridge the title stays the product name until the handshake shows whether the host is synthetic.
        Title = App.Bridge is null ? ProductTitle + SyntheticTitleSuffix : ProductTitle;
        SetUpTitleBar();
        ApplyWindowIcon();
        FocusRelease.Attach(RootGrid);
        Closed += (_, _) =>
        {
            IsClosed = true;
            PrototypeSettings.Motion.FinishTransition();
        };

        // Plan P1 item 4: default test size 1200 x 850 client logical units.
        WindowChrome.ResizeClientLogical(this, 1200, 850);
        WindowChrome.FitToWorkArea(this);
        // Minimum 800 x 620 logical units (as the Qt window). The physical minimum moves with the DPI, so it is applied
        // again whenever the XamlRoot reports a scale change.
        WindowChrome.ApplyMinimumSize(this);
        var minimumSizeHooked = false;
        RootGrid.Loaded += (_, _) =>
        {
            WindowChrome.ApplyMinimumSize(this);
            if (minimumSizeHooked || RootGrid.XamlRoot is not { } xamlRoot) return;
            minimumSizeHooked = true;
            PopupBackdrop.Attach(this, RootGrid);
            xamlRoot.Changed += (_, _) => { if (!IsClosed) WindowChrome.ApplyMinimumSize(this); };
        };
        ApplyTheme(PrototypeSettings.Theme);
        SystemAppearance.Start(DispatcherQueue);
        SystemAppearance.Changed += OnSystemAppearanceChanged;
        Closed += (_, _) => SystemAppearance.Changed -= OnSystemAppearanceChanged;
        if (App.Bridge is not null)
        {
            AppWindow.Closing += OnHostWindowClosing;
            App.Bridge.EventReceived += OnHostEvent;
            Closed += (_, _) =>
            {
                App.Bridge.EventReceived -= OnHostEvent;
                _ = App.Bridge.DisposeAsync();
            };
            _ = ConfigureForHostAsync();
        }
    }

    /// <summary>Waits for the handshake: the title, theme and pages depend on whether the host is real or synthetic.</summary>
    private async Task ConfigureForHostAsync()
    {
        try
        {
            var boot = await App.BridgeBootstrap!;
            JsonElement windowState = default;
            if (RealHost && App.Bridge!.Supports("window.get_state"))
            {
                try
                {
                    var saved = (await App.Bridge.RequestAsync("window.get_state", new { })).Obj("state");
                    if (saved.ValueKind == JsonValueKind.Object) windowState = saved.Clone();
                }
                catch (Exception) { /* placement is a convenience */ }
            }
            DispatcherQueue.TryEnqueue(() =>
            {
                if (!RealHost)
                {
                    // Only now is it known that the host is the synthetic one.
                    Title = ProductTitle + SyntheticTitleSuffix;
                    TitleText.Text = Title;
                    return;
                }
                Title = ProductTitle;
                TitleText.Text = Title;
                var theme = boot.Obj("settings").Obj("settings").Str("theme");
                ApplyTheme(theme switch { "dark" => ElementTheme.Dark, "auto" => ElementTheme.Default, _ => ElementTheme.Light });
                PrototypeSettings.ReduceMotion = boot.Obj("settings").Obj("settings").Bool("reduce_motion");
                Appearance.Apply(this, boot.Obj("settings").Obj("settings"));
                RestoreWindowState(windowState);
                StartHostWatchers();
                // The first page was chosen before the handshake finished; reselect with the real host's pages.
                ContentFrame.Tag = null;
                ShowTag(SelectedTag() ?? "translation");
            });
        }
        catch (Exception)
        {
            // A failed handshake is reported by the pages (Disconnected); nothing to configure.
        }
    }

    /// <summary>
    /// The content extends into the title bar so the background reaches the top edge; the system caption buttons stay (their background is
    /// transparent). Without title bar customization the system title bar stays and AppTitleBar is collapsed.
    /// </summary>
    private void SetUpTitleBar()
    {
        try
        {
            if (!AppWindowTitleBar.IsCustomizationSupported()) return;
            ExtendsContentIntoTitleBar = true;
            SetTitleBar(AppTitleBar);
            AppTitleBar.Visibility = Visibility.Visible;
            TitleText.Text = Title;
            var bar = AppWindow.TitleBar;
            bar.ButtonBackgroundColor = Windows.UI.Color.FromArgb(0, 0, 0, 0);
            bar.ButtonInactiveBackgroundColor = Windows.UI.Color.FromArgb(0, 0, 0, 0);
            AppTitleBar.SizeChanged += (_, _) => SyncTitleBarInsets();
            AppTitleBar.Loaded += (_, _) => SyncTitleBarInsets();
            AppWindow.Changed += (_, _) => DispatcherQueue.TryEnqueue(SyncTitleBarInsets);
        }
        catch (Exception)
        {
            ExtendsContentIntoTitleBar = false;
            AppTitleBar.Visibility = Visibility.Collapsed;
        }
    }

    /// <summary>Leaves room for the system caption buttons and keeps the theme button clickable inside the drag area.</summary>
    private void SyncTitleBarInsets()
    {
        if (IsClosed || !ExtendsContentIntoTitleBar || AppTitleBar.XamlRoot is not { } root) return;
        try
        {
            var scale = root.RasterizationScale;
            TitleInsetColumn.Width = new GridLength(AppWindow.TitleBar.RightInset / scale);
            var origin = TitleThemeButton.TransformToVisual(null).TransformPoint(new Windows.Foundation.Point(0, 0));
            var rect = new Windows.Graphics.RectInt32((int)(origin.X * scale), (int)(origin.Y * scale),
                (int)(TitleThemeButton.ActualWidth * scale), (int)(TitleThemeButton.ActualHeight * scale));
            Microsoft.UI.Input.InputNonClientPointerSource.GetForWindowId(AppWindow.Id)
                .SetRegionRects(Microsoft.UI.Input.NonClientRegionKind.Passthrough, new[] { rect });
        }
        catch (Exception) { /* the button still works where the system treats controls as client area */ }
    }

    private void OnTitleThemeClick(object sender, RoutedEventArgs e) => _ = CycleThemeAsync();

    public void ApplyTheme(ElementTheme theme)
    {
        PrototypeSettings.Theme = theme;
        ReapplyTheme();
        UpdateThemeItem();
    }

    /// <summary>
    /// "Follow the system" is resolved here to an explicit Light or Dark from the CURRENT system app mode instead of leaving the element
    /// theme at Default (which would keep the mode the app started with), so a system theme change reaches the page, the dialogs
    /// (HostUi.CreateDialog copies the effective theme) and the title bar. Under high contrast the element theme stays Default so the
    /// high contrast resources win. The title bar colours follow the same decision.
    /// </summary>
    private void ReapplyTheme()
    {
        var highContrast = SystemAppearance.HighContrast;
        var theme = PrototypeSettings.Theme;
        var effective = highContrast
            ? ElementTheme.Default
            : theme == ElementTheme.Default ? (SystemAppearance.IsSystemDark ? ElementTheme.Dark : ElementTheme.Light) : theme;
        RootGrid.RequestedTheme = effective;
        WindowChrome.ApplyTitleBar(this, effective == ElementTheme.Dark, _acrylicActive, highContrast);
        if (ExtendsContentIntoTitleBar)
        {
            var ink = highContrast ? (Windows.UI.Color?)null : effective == ElementTheme.Dark ? Microsoft.UI.Colors.White : Microsoft.UI.Colors.Black;
            AppWindow.TitleBar.ButtonForegroundColor = ink;
            AppWindow.TitleBar.ButtonInactiveForegroundColor = ink is null ? null : Windows.UI.Color.FromArgb(160, ink.Value.R, ink.Value.G, ink.Value.B);
        }
    }

    /// <summary>The system theme, transparency switch or high contrast changed while the app runs.</summary>
    private void OnSystemAppearanceChanged()
    {
        if (IsClosed) return;
        ReapplyTheme();
        Appearance.OnSystemChanged(this);
    }

    private bool _acrylicActive;

    // ---- appearance hooks used by Infrastructure/Appearance.cs -----------------------------------------------
    /// <summary>Set once Closed fires. Pages unloaded during teardown must not touch the window (SystemBackdrop
    /// access after close is an access violation, not a catchable exception).</summary>
    public bool IsClosed { get; private set; }

    public bool AcrylicSupported
    {
        get
        {
            try { return Microsoft.UI.Composition.SystemBackdrops.DesktopAcrylicController.IsSupported(); }
            catch (Exception) { return false; }
        }
    }

    public bool MicaSupported
    {
        get
        {
            try { return Microsoft.UI.Composition.SystemBackdrops.MicaController.IsSupported(); }
            catch (Exception) { return false; }
        }
    }

    /// <summary>Sets the system backdrop: "mica", "acrylic" or anything else for none; returns whether a material is active afterwards.</summary>
    public bool SetMaterial(string kind)
    {
        bool active;
        try
        {
            switch (kind)
            {
                case "mica":
                    if (SystemBackdrop is not Microsoft.UI.Xaml.Media.MicaBackdrop) SystemBackdrop = new Microsoft.UI.Xaml.Media.MicaBackdrop();
                    active = true;
                    break;
                case "acrylic":
                    if (SystemBackdrop is not Microsoft.UI.Xaml.Media.DesktopAcrylicBackdrop) SystemBackdrop = new Microsoft.UI.Xaml.Media.DesktopAcrylicBackdrop();
                    active = true;
                    break;
                default:
                    if (SystemBackdrop is not null) SystemBackdrop = null;
                    active = false;
                    break;
            }
        }
        catch (Exception) { active = false; }
        // With Acrylic the caption stays the system default so the frame matches what is behind it.
        var acrylicActive = active && kind == "acrylic";
        if (acrylicActive != _acrylicActive)
        {
            _acrylicActive = acrylicActive;
            ReapplyTheme();
        }
        return active;
    }

    public void SetBackgroundImage(object? source)
    {
        BackgroundImageLayer.Source = source as Microsoft.UI.Xaml.Media.ImageSource;
        BackgroundImageLayer.Visibility = source is null ? Visibility.Collapsed : Visibility.Visible;
    }

    public void SetBackgroundScrim(double opacity) => BackgroundScrim.Opacity = opacity;

    public void ApplyFontBold(bool bold) => Nav.FontWeight = bold ? Microsoft.UI.Text.FontWeights.SemiBold : Microsoft.UI.Text.FontWeights.Normal;

    // ---- window placement (W06) and UI-thread watchdog (W07) ------------------------------------------------
    private volatile string _currentPage = string.Empty;
    private long _beatTicks = Environment.TickCount64;
    private DispatcherTimer? _beatTimer;
    private CancellationTokenSource? _watchdog;
    private Microsoft.UI.Dispatching.DispatcherQueueTimer? _placementSave;
    private Windows.Graphics.RectInt32 _normalRect;
    private bool _haveNormalRect;

    private void RestoreWindowState(JsonElement state)
    {
        try
        {
            if (state.ValueKind == JsonValueKind.Object)
            {
                var areas = DisplayArea.FindAll()
                    .Select(a => (a.WorkArea.X, a.WorkArea.Y, a.WorkArea.Width, a.WorkArea.Height)).ToList();
                var (minWidth, minHeight) = WindowChrome.MinOuterPhysicalSize(this);
                var fit = AppearanceMath.FitSavedWindow((int)state.Int("x"), (int)state.Int("y"), (int)state.Int("width"), (int)state.Int("height"), areas, minWidth, minHeight);
                if (fit is { } rect) AppWindow.MoveAndResize(new Windows.Graphics.RectInt32(rect.X, rect.Y, rect.Width, rect.Height));
                if (state.Bool("maximized") && AppWindow.Presenter is OverlappedPresenter presenter) presenter.Maximize();
            }
        }
        catch (Exception)
        {
            // Placement is a convenience; the default placement stays.
        }
        RememberNormalRect();
        AppWindow.Changed += (_, args) =>
        {
            if (args.DidSizeChange || args.DidPositionChange || args.DidPresenterChange) SchedulePlacementSave();
        };
    }

    private void RememberNormalRect()
    {
        if (AppWindow.Presenter is OverlappedPresenter { State: OverlappedPresenterState.Restored })
        {
            _normalRect = new Windows.Graphics.RectInt32(AppWindow.Position.X, AppWindow.Position.Y, AppWindow.Size.Width, AppWindow.Size.Height);
            _haveNormalRect = true;
        }
    }

    private void SchedulePlacementSave()
    {
        RememberNormalRect();
        _placementSave ??= DispatcherQueue.CreateTimer();
        _placementSave.Interval = TimeSpan.FromMilliseconds(1000);
        _placementSave.IsRepeating = false;
        _placementSave.Tick -= OnPlacementSaveTick;
        _placementSave.Tick += OnPlacementSaveTick;
        _placementSave.Start();
    }

    private async void OnPlacementSaveTick(Microsoft.UI.Dispatching.DispatcherQueueTimer sender, object args)
    {
        if (!_haveNormalRect || App.Bridge is null || !App.Bridge.IsConnected || _closeAllowed) return;
        var maximized = AppWindow.Presenter is OverlappedPresenter { State: OverlappedPresenterState.Maximized };
        try
        {
            await App.Bridge.RequestAsync("window.save_state",
                new { x = _normalRect.X, y = _normalRect.Y, width = _normalRect.Width, height = _normalRect.Height, maximized }, mutation: true);
        }
        catch (Exception)
        {
            // Not saving the placement must never disturb the user.
        }
    }

    /// <summary>
    /// UI-thread heartbeat: a timer on the UI thread stamps a tick counter; a background loop reports a stall to
    /// the host when the stamp is older than 2.5 s and again, with the full duration, when the UI recovers.
    /// The host only logs the page identifier and duration. This never enables a disabled native window:
    /// WinUI has no Qt active-modal-widget predicate, so doing so could bypass a real file picker/modal.
    /// </summary>
    private void StartHostWatchers()
    {
        if (_beatTimer is not null || App.Bridge is null || !App.Bridge.Supports("diagnostics.ui_stall")) return;
        Interlocked.Exchange(ref _beatTicks, Environment.TickCount64);
        _beatTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(500) };
        _beatTimer.Tick += (_, _) => Interlocked.Exchange(ref _beatTicks, Environment.TickCount64);
        _beatTimer.Start();
        _watchdog = new CancellationTokenSource();
        var token = _watchdog.Token;
        Closed += (_, _) => { _watchdog.Cancel(); _beatTimer?.Stop(); };
        _ = Task.Run(async () =>
        {
            var monitor = new UiHeartbeatMonitor();
            while (!token.IsCancellationRequested)
            {
                try { await Task.Delay(500, token); } catch (OperationCanceledException) { return; }
                var last = Interlocked.Read(ref _beatTicks);
                var now = Environment.TickCount64;
                if (monitor.Poll(now, last) is { } report)
                {
                    try
                    {
                        await App.Bridge!.RequestAsync("diagnostics.ui_stall",
                            new { duration_ms = report.DurationMs, page = _currentPage, recovered = report.Recovered }, mutation: true);
                    }
                    catch (Exception) { /* diagnostics only */ }
                }
            }
        });
    }

    /// <summary>
    /// Selects a navigation item by tag, as pages that point at another page need. "terms" and "components" are no navigation entries any more: with the real host they open
    /// the matching Settings route (so every older caller keeps working); the other hosts have neither page.
    /// </summary>
    public void NavigateTo(string tag)
    {
        if (tag is "terms" or "components")
        {
            if (RealHost) NavigateToSettings(tag);
            return;
        }
        var item = Nav.MenuItems.Concat(Nav.FooterMenuItems).OfType<NavigationViewItem>().FirstOrDefault(i => i.Tag as string == tag);
        if (item is not null) Nav.SelectedItem = item;
    }

    /// <summary>
    /// A dot on the "设置" navigation item (and on its "术语与专名" route) while the terms page holds a table or prompt draft that was not saved
    /// (the page stays cached while another page or route is shown, so the draft survives; the dot says it is still there). Closing the window asks about it as well.
    /// </summary>
    public void SetTermsDraftBadge(bool unsaved)
    {
        if (SettingsNavigationItem is { } item)
        {
            item.InfoBadge = unsaved ? new InfoBadge() : null;
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetHelpText(item, unsaved ? "有未保存的术语表草稿" : string.Empty);
        }
        if (_realPages.TryGetValue(typeof(ProductSettingsPage), out var settings)) ((ProductSettingsPage)settings).MarkRoute("terms", unsaved);
    }

    /// <summary>The tag of the selected navigation entry ("settings" for the built-in item), null when nothing is selected.</summary>
    private string? SelectedTag() => Nav.SelectedItem is NavigationViewItem item ? (ReferenceEquals(item, Nav.SettingsItem) ? "settings" : item.Tag as string) : null;

    /// <summary>
    /// THE mapping from a navigation tag to a page: the one place that decides it, for a selection and for the reselection after the handshake
    /// (docs/winui-ui-parity-plan-20261030.md 3.5). Without a bridge this is the in-process prototype; with the real host every entry has its page; the
    /// synthetic host serves only the translation workspace and the settings, anything else is the placeholder, which is given its tag.
    /// </summary>
    internal static Type PageFor(string tag)
    {
        var bridge = App.Bridge is not null;
        var real = RealHost;
        return tag switch
        {
            "translation" => !bridge ? typeof(TranslationPage) : real ? typeof(TranslationWorkspacePage) : typeof(HostWorkspacePage),
            "settings" => !bridge ? typeof(SettingsPage) : real ? typeof(ProductSettingsPage) : typeof(HostSettingsPage),
            "speech" when real => typeof(SpeechPage),
            "online" when real => typeof(OnlinePage),
            "submission" when real => typeof(SubmissionPage),
            "terms" when real => typeof(TermsPage),
            "components" when real => typeof(ComponentsPage),
            _ => typeof(PlaceholderPage),
        };
    }

    /// <summary>Shows the page of <paramref name="tag"/>; only the placeholder takes the tag as its parameter.</summary>
    private void ShowTag(string tag)
    {
        var page = PageFor(tag);
        if (RealHost)
        {
            if (ContentFrame.Content is ProductSettingsPage oldSettings) oldSettings.ReleaseEmbeddedPage();
            var target = SharedPage(page);
            if (target is SpeechPage speech) speech.ShowWorkspace();
            if (target is OnlinePage online) online.ShowWorkspace();
            if (target is SubmissionPage submission) submission.ShowWorkspace();
            _currentPage = target.GetType().Name;
            PrototypeSettings.Motion.FinishTransition();
            ContentFrame.Content = target;
            if (target is ProductSettingsPage settings) settings.ResumeEmbeddedPage();
            if (target is TranslationWorkspacePage translation) _translationWorkspace = translation;
            return;
        }
        Navigate(page, page == typeof(PlaceholderPage) ? tag : null);
    }

    internal T SharedPage<T>() where T : Page, new() => (T)SharedPage(typeof(T));

    private Page SharedPage(Type type)
    {
        if (!_realPages.TryGetValue(type, out var page))
        {
            page = (Page)Activator.CreateInstance(type)!;
            _realPages[type] = page;
            if (page is TermsPage terms) _termsPage = terms;
            if (page is SpeechPage speech) speech.SettingsRouteRequested += NavigateToSettings;
            if (page is SubmissionPage submission) submission.SettingsRouteRequested += NavigateToSettings;
        }
        return page;
    }

    /// <summary>
    /// Settings > 排版与检查 > "检查字幕与人名...": the check belongs to the open subtitle file, so this shows the translation page and opens the check there
    /// (the translation page says so when no file is open).
    /// </summary>
    public void OpenSubtitleCheck()
    {
        if (!RealHost) return;
        NavigateTo("translation");
        DispatcherQueue.TryEnqueue(() => SharedPage<TranslationWorkspacePage>().RequestCheck());
    }

    public void NavigateToSettings(string route)
    {
        if (!RealHost) { NavigateTo("settings"); return; }
        NavigateTo("settings");
        SharedPage<ProductSettingsPage>().SelectRoute(route);
    }

    public string DescribeWindow() => WindowChrome.Describe(this);

    public void ResizeClient(double logicalWidth, double logicalHeight)
    {
        WindowChrome.ResizeClientLogical(this, logicalWidth, logicalHeight);
    }

    private void OnNavLoaded(object sender, RoutedEventArgs e)
    {
        // The built-in settings item is localised by the OS resource pack, which an unpackaged app may not get (it can
        // show the English word): name it explicitly, for the label and for screen readers. It gets the product line icon and a tag like the others.
        if (Nav.SettingsItem is NavigationViewItem settingsItem)
        {
            settingsItem.Content = "设置";
            settingsItem.Tag = "settings";
            settingsItem.Icon = IconBinding.Line(LineIconKind.Settings);
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(settingsItem, "设置");
        }
        if (!_shellHooked)
        {
            _shellHooked = true;
            HookShell();
        }
        OnNavDisplayModeChanged(Nav, null);
        UpdateThemeItem();
        if (Nav.SelectedItem is null && Nav.MenuItems.Count > 0)
        {
            Nav.SelectedItem = Nav.MenuItems[0];
        }
    }

    /// <summary>Ctrl+1 ... Ctrl+5 and their tool tips.</summary>
    private void HookShell()
    {
        for (var i = 0; i < PageTags.Length; i++)
        {
            var tag = PageTags[i];
            var chord = KeyChords.Page(i + 1);
            KeyboardMap.Bind(RootGrid, "shell", "nav.page." + tag, chord, () => NavigateTo(tag));
            var item = Nav.MenuItems.Concat(Nav.FooterMenuItems).OfType<NavigationViewItem>().FirstOrDefault(entry => entry.Tag as string == tag);
            if (item?.Content is string label) ToolTipService.SetToolTip(item, KeyboardMap.Hint(label, chord));
        }
    }

    /// <summary>The hamburger button only exists when the pane is not expanded (an expanded pane is always open).</summary>
    private void OnNavDisplayModeChanged(NavigationView sender, NavigationViewDisplayModeChangedEventArgs? args)
    {
        Nav.IsPaneToggleButtonVisible = Nav.DisplayMode != NavigationViewDisplayMode.Expanded;
    }

    /// <summary>The theme item shows the CURRENT mode (sun, moon or screen) and says in its tool tip what a click switches to.</summary>
    private void UpdateThemeItem()
    {
        var (icon, text, next) = PrototypeSettings.Theme switch
        {
            ElementTheme.Dark => ("QuietHours", "主题：深色", "跟随系统"),
            ElementTheme.Default => ("Monitor", "主题：跟随系统", "浅色"),
            _ => ("Brightness", "主题：浅色", "深色"),
        };
        if (App.Bridge is { IsConnected: true } && Appearance.SavedSettings is { ValueKind: JsonValueKind.Object } saved)
        {
            var mode = saved.Str("winui_background_mode", "legacy");
            var (nextTheme, nextMode) = AppearanceMath.NextQuickState(saved.Str("theme"), mode, MicaSupported, AcrylicSupported);
            var themeName = PrototypeSettings.Theme switch { ElementTheme.Dark => "深色", ElementTheme.Default => "跟随系统", _ => "浅色" };
            var modeName = mode switch { "mica" => " Mica", "acrylic" => " Acrylic", "image" => " 图片", _ => string.Empty };
            text = "主题：" + themeName + modeName;
            next = (nextTheme == "dark" ? "深色" : "浅色") + (nextMode == "mica" ? " Mica" : " Acrylic");
        }
        IconBinding.SetName(ThemeItem, icon);
        ThemeItem.Content = text;
        ToolTipService.SetToolTip(ThemeItem, $"{text}。点击切换为{next}并保存。");
        ToolTipService.SetToolTip(TitleThemeButton, $"{text}。点击切换为{next}并保存。");
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(ThemeItem, text);
    }

    private void OnNavItemInvoked(NavigationView sender, NavigationViewItemInvokedEventArgs args)
    {
        if (args.InvokedItemContainer == ThemeItem) _ = CycleThemeAsync();
    }

    /// <summary>
    /// Light, then dark, then follow the system, then light again. The choice is saved at once, like a change of the theme on the settings page
    /// (the host's complete settings transaction through HostSettings.UpdateAsync), and applied from what the host answers. Without a connection
    /// (the in-process prototype) the theme only changes in the window. A failure keeps the old theme and says so.
    /// </summary>
    private async Task CycleThemeAsync()
    {
        if (_themeBusy) return;
        if (App.Bridge is null)
        {
            ApplyTheme(PrototypeSettings.Theme switch { ElementTheme.Light => ElementTheme.Dark, ElementTheme.Dark => ElementTheme.Default, _ => ElementTheme.Light });
            return;
        }
        if (!App.Bridge.IsConnected)
        {
            Notices.Post("theme.save", NoticeSeverity.Error, "没有连接到后台服务，主题没有改变。");
            return;
        }
        _themeBusy = true;
        try
        {
            // A settings control previews at once but writes shortly afterwards. Flush that pending choice first: otherwise
            // the quick action would calculate from the old saved Mica/theme pair and undo the preview the user just chose.
            if (_realPages.TryGetValue(typeof(ProductSettingsPage), out var settingsPage))
            {
                var settings = (ProductSettingsPage)settingsPage;
                if (settings.HasPendingSave) await settings.FlushAsync();
                if (settings.HasPendingSave)
                {
                    Notices.Post("theme.save", NoticeSeverity.Error, "外观设置尚未保存，主题没有改变；请处理保存错误后重试。");
                    return;
                }
            }
            // Dark Mica → dark Acrylic → light Mica → light Acrylic: one complete settings transaction for theme and mode.
            var current = Appearance.SavedSettings;
            var (theme, mode) = AppearanceMath.NextQuickState(current.ValueKind == JsonValueKind.Object ? current.Str("theme") : "",
                current.ValueKind == JsonValueKind.Object ? current.Str("winui_background_mode", "legacy") : "legacy", MicaSupported, AcrylicSupported);
            var saved = await HostSettings.UpdateAsync(new Dictionary<string, object?> { ["theme"] = theme, ["winui_background_mode"] = mode });
            ApplyTheme(saved.Str("theme") switch { "dark" => ElementTheme.Dark, "auto" => ElementTheme.Default, _ => ElementTheme.Light });
            Notices.Dismiss("theme.save");
        }
        catch (Exception ex)
        {
            Notices.Post("theme.save", NoticeSeverity.Error, $"主题没有改变：{HostUi.Describe(ex)}");
        }
        finally
        {
            _themeBusy = false;
            UpdateThemeItem();
        }
    }

    private async void OnNavSelectionChanged(NavigationView sender, NavigationViewSelectionChangedEventArgs args)
    {
        if (App.BridgeBootstrap is not null && !App.BridgeBootstrap.IsCompleted)
        {
            // The host kind decides the pages. Wait for the handshake (ConfigureForHostAsync repeats the choice).
            try { await App.BridgeBootstrap; } catch (Exception) { /* pages show the failure */ }
        }

        var tag = args.IsSettingsSelected ? "settings" : args.SelectedItemContainer?.Tag as string;
        if (tag is not null) ShowTag(tag);
    }

    private void OnHostEvent(JsonElement message)
    {
        var eventName = message.GetProperty("event").GetString();
        if (HostNotices.IsNoticeEvent(eventName))
        {
            // The two hand-off events belong to the shell, not to a page: the page that triggered them may no longer be showing, and an automatic
            // page switch must not hide the result. The notice goes up first, then the switch the host asked for (online "自动跳转", once per queue drain).
            var payload = message.GetProperty("payload").Clone();
            DispatcherQueue.TryEnqueue(() =>
            {
                if (HostNotices.FromEvent(eventName, payload, NavigateTo) is { } notice)
                    Notices.Post(notice.Id, notice.Severity, notice.Message, notice.Title, notice.ActionText, notice.Action);
                if (eventName == HostNotices.OnlineNotice && payload.Str("navigate") is { Length: > 0 } target and ("translation" or "speech"))
                    NavigateTo(target);
            });
        }
        if (eventName == "app.activation_requested")
            DispatcherQueue.TryEnqueue(() =>
            {
                if (AppWindow.Presenter is OverlappedPresenter presenter) presenter.Restore();
                Activate();
            });
    }

    private bool HasUnsubmittedDrafts =>
        (_hostWorkspace?.HasUnsubmittedDrafts ?? false) || (_translationWorkspace?.HasUnsubmittedDrafts ?? false);

    /// <summary>The terms page (a Settings route, whether its groups or its management view is showing) keeps unsaved table and prompt drafts while it is cached (TermsPage.HasUnsavedDraft); closing would discard them.</summary>
    private bool HasUnsavedTermsDraft => _termsPage?.HasUnsavedDraft ?? false;

    /// <summary>Which kinds of unsaved edits would be lost by closing, worded for the confirmation dialog (empty = none).</summary>
    private string DescribeUnsavedEdits()
    {
        var parts = new List<string>();
        if (HasUnsubmittedDrafts) parts.Add("尚未提交的译文输入（已提交的译文会保存在工作区）");
        if (HasUnsavedTermsDraft) parts.Add("术语页中尚未保存的表格草稿（点“确定”才会保存）");
        return string.Join("；", parts);
    }

    private async void OnHostWindowClosing(AppWindow sender, AppWindowClosingEventArgs args)
    {
        if (_closeAllowed || App.Bridge is null) return;
        args.Cancel = true;
        if (_closePending) return;
        _closePending = true;
        try
        {
            var unsaved = DescribeUnsavedEdits();
            if (unsaved.Length > 0)
            {
                var confirmation = HostUi.CreateDialog(RootGrid.XamlRoot, "尚有未保存的编辑",
                    $"关闭会放弃：{unsaved}。可以返回继续编辑。", primary: "放弃并关闭", close: "返回编辑");
                if (await confirmation.ShowAsync() != ContentDialogResult.Primary) return;
            }
            // Settings are written a moment after they are changed: what is still waiting is written before the host is asked to close.
            if (App.Bridge.IsConnected) await PendingSaves.FlushAllAsync(TimeSpan.FromSeconds(4));
            if (App.Bridge.IsConnected && App.Bridge.Supports("app.busy"))
            {
                try
                {
                    var busy = (await App.Bridge.RequestAsync("app.busy", new { })).Strings("busy");
                    if (busy.Contains("submission"))
                    {
                        var upload = HostUi.CreateDialog(RootGrid.XamlRoot, "投稿正在上传",
                            "关闭程序会取消正在进行的上传。若已进入最终提交阶段，稿件可能已被 B 站接收，结果会记为“待核对”，请到 B 站创作中心确认，不要直接重复投稿。",
                            primary: "取消上传并关闭", close: "返回");
                        if (await upload.ShowAsync() != ContentDialogResult.Primary) return;
                    }
                }
                catch (Exception)
                {
                    // The close sequence below reports connection problems itself.
                }
            }
            if (!App.Bridge.IsConnected)
            {
                // Closing during startup is still a normal close, rather than an unexplained EOF.
                if (App.BridgeBootstrap is not null && !App.BridgeBootstrap.IsCompleted)
                {
                    try { await App.BridgeBootstrap; }
                    catch (Exception) { /* Failed handshakes have no business state to flush. */ }
                }
                if (!App.Bridge.IsConnected)
                {
                    _closeAllowed = true;
                    Close();
                    return;
                }
            }
            var result = await App.Bridge.RequestAsync("app.request_close", new { }, mutation: true);
            if (!result.GetProperty("can_exit").GetBoolean() && result.Str("phase") == "stopping")
            {
                var (waited, returned) = await WaitForStopAsync(result);
                if (returned)
                {
                    await App.Bridge.RequestAsync("app.close_action", new { action = "return" }, mutation: true);
                    return;
                }
                result = waited;
            }
            while (!result.GetProperty("can_exit").GetBoolean())
            {
                var saveFailed = result.GetProperty("phase").GetString() == "save_failed";
                var choice = HostUi.CreateDialog(RootGrid.XamlRoot,
                    saveFailed ? "保存失败" : "正在停止任务",
                    saveFailed ? "工作内容未能保存。可以重试保存、返回程序，或明确放弃保存后退出。" : "停止尚未完成。返回程序后，已经停止的任务需要手动重新启动。",
                    primary: saveFailed ? "重试保存" : "继续等待",
                    secondary: saveFailed ? "放弃保存并退出" : null,
                    close: "返回程序");
                var selected = await choice.ShowAsync();
                if (selected == ContentDialogResult.None)
                {
                    await App.Bridge.RequestAsync("app.close_action", new { action = "return" }, mutation: true);
                    return;
                }
                result = selected == ContentDialogResult.Primary && !saveFailed
                    ? await App.Bridge.RequestAsync("app.request_close", new { }, mutation: true)
                    : await App.Bridge.RequestAsync("app.close_action", new { action = selected == ContentDialogResult.Primary ? "retry" : "explicit_exit" }, mutation: true);
            }
            _closeAllowed = true;
            Close();
        }
        catch (Exception ex)
        {
            await ShowCloseFailureAsync(ex.Message);
        }
        finally { _closePending = false; }
    }

    /// <summary>
    /// Shows a waiting dialog while the host stops running work and saves, polling the host's own
    /// idempotent close request. Returns the latest close state and whether the user chose to return.
    /// </summary>
    private async Task<(JsonElement Result, bool Returned)> WaitForStopAsync(JsonElement result)
    {
        var dialog = HostUi.CreateDialog(RootGrid.XamlRoot, "正在安全停止",
            new StackPanel
            {
                Spacing = 12,
                Children =
                {
                    new ProgressRing { IsActive = true, Width = 32, Height = 32, HorizontalAlignment = HorizontalAlignment.Left },
                    new TextBlock { Text = "正在停止翻译、语音转录、下载等后台任务并保存工作区，请稍候。已完成的译文会被保留，未完成的下载会保留已下载部分。", TextWrapping = TextWrapping.Wrap },
                },
            },
            close: "返回程序");
        var shown = dialog.ShowAsync().AsTask();
        var returned = false;
        try
        {
            for (var attempt = 0; attempt < 120 && !shown.IsCompleted; attempt++)
            {
                await Task.WhenAny(Task.Delay(500), shown);
                if (shown.IsCompleted) break;
                result = await App.Bridge!.RequestAsync("app.request_close", new { }, mutation: true);
                if (result.GetProperty("can_exit").GetBoolean() || result.Str("phase") != "stopping") break;
            }
            // Decide before Hide(): hiding also completes the dialog task.
            returned = shown.IsCompleted && !result.GetProperty("can_exit").GetBoolean();
        }
        finally { dialog.Hide(); }
        return (result, returned);
    }

    private async Task ShowCloseFailureAsync(string message)
    {
        var dialog = HostUi.CreateDialog(RootGrid.XamlRoot, "暂时无法完成关闭", message, close: "返回程序");
        await dialog.ShowAsync();
    }

    private void Navigate(Type page, object? parameter)
    {
        if (ContentFrame.CurrentSourcePageType == page && Equals(ContentFrame.Tag, parameter))
        {
            return;
        }

        ContentFrame.Tag = parameter;
        _currentPage = page.Name;
        PrototypeSettings.Motion.FinishTransition();
        // A short slide up from the bottom, like the Qt page change; with "reduce motion" the page simply appears.
        NavigationTransitionInfo transition = PrototypeSettings.ReduceMotion
            ? new SuppressNavigationTransitionInfo()
            : new SlideNavigationTransitionInfo { Effect = SlideNavigationTransitionEffect.FromBottom };
        ContentFrame.Navigate(page, parameter, transition);
        if (ContentFrame.Content is HostWorkspacePage workspace) _hostWorkspace = workspace;
        if (ContentFrame.Content is TranslationWorkspacePage translation) _translationWorkspace = translation;
        if (ContentFrame.Content is TermsPage terms) _termsPage = terms;
    }

    /// <summary>The title-bar, task-bar and Alt+Tab icon: the ICO that the build generated from the product SVG, next to the exe. Without it (a direct dotnet build) the default icon stays.</summary>
    private void ApplyWindowIcon()
    {
        try
        {
            var path = System.IO.Path.Combine(AppContext.BaseDirectory, "Assets", "VideoRepublishForge.ico");
            if (System.IO.File.Exists(path)) AppWindow.SetIcon(path);
            else System.Diagnostics.Debug.WriteLine($"VideoRepublishForge: window icon not set, {path} does not exist (build.ps1 generates it).");
        }
        catch (Exception ex)
        {
            System.Diagnostics.Debug.WriteLine($"VideoRepublishForge: window icon not set: {ex.Message}");
        }
    }
}
