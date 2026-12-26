using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Windows.ApplicationModel.DataTransfer;
using Windows.System;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>The current Qt source / (details | queue) layout, its drawers and the existing download-parameter form.</summary>
public sealed partial class OnlinePage
{
    /// <summary>Qt's thresholds: the workspace (source pane + right region) is compact below 760; details and queue sit side by side once the right region alone reaches 880.</summary>
    private const double SourceCompactWidth = 760;
    private const double DetailsQueueWidth = 880;
    private const double SourcePaneMin = 220;
    private const double SourcePaneMax = 420;
    private const double SourceDividerWidth = 5;

    /// <summary>The one set of layout facts. Every size change goes through <see cref="ComputeFacts"/>; nothing else derives them.</summary>
    private readonly record struct WorkspaceFacts(bool SourceNarrow, double SourceWidth, double RightWidth, bool QueueBeside);
    private bool _sourceNarrow;
    private bool _sourceDrawerOpen;
    private bool _filterDrawerOpen;
    private bool _showingSettings;
    private double _workspaceWidth;
    private WorkspaceFacts _facts;
    private double _sourcePaneWidth = 300;
    private double _detailsShare = 320d / 880d;
    private ContentDialog? _parametersDialog;
    private string? _parameterResultId;
    /// <summary>The action the parameter dialog closed with: queue, transcribe or subtitle (null = cancelled).</summary>
    private string? _parameterMode;

    private void InitializeWorkspace()
    {
        Canvas.SetZIndex(SourceScrim, 2);
        Canvas.SetZIndex(SourcePane, 3);
        Canvas.SetZIndex(FilterScrim, 2);
        Canvas.SetZIndex(FilterPane, 3);
        SourceGrip.DragDelta += (_, delta) =>
        {
            if (_sourceNarrow) return;
            _sourcePaneWidth = Math.Clamp(_sourcePaneWidth + delta, SourcePaneMin, Math.Min(SourcePaneMax, Math.Max(SourcePaneMin, _workspaceWidth - 320)));
            ApplyWorkspaceLayout(_workspaceWidth);
        };
        DetailsQueueGrip.DragDelta += (_, delta) =>
        {
            if (!_queueBeside) return;
            var width = Math.Max(1, _facts.RightWidth - 5);
            _detailsShare = Math.Clamp(DetailsColumn.ActualWidth + delta, 260, Math.Max(260, width - 360)) / width;
            ArrangeDetailsQueue();
        };
        ActualThemeChanged += (_, _) =>
        {
            if (_ready) ApplyWorkspaceLayout(_workspaceWidth);
        };
    }

    /// <summary>The settings page embeds this same Page so its XamlRoot, event subscriptions and dialogs stay attached.</summary>
    public UIElement GetSettingsContent()
    {
        ActivateSettings();
        return this;
    }

    private UIElement? _settingsCard;
    private ContentDialog? _optionsDialog;

    public void ActivateSettings()
    {
        if (_showingSettings) return;
        _sourceDrawerOpen = _filterDrawerOpen = false;
        Content = null;
        _showingSettings = true;
        Content = _settingsCard ??= BuildSettingsCard();
    }

    /// <summary>
    /// 设置 → 在线视频下载, as in Qt: ONE card "访问与下载设置" with the Cookie and POT Provider status lines and the buttons "刷新 Cookie" and "在线视频设置...".
    /// The settings themselves (登录与 Cookie, 下载与网络, 下载结果与自动化, YouTube 访问令牌, 自定义工具路径) are in the dialog that button opens.
    /// </summary>
    private UIElement BuildSettingsCard()
    {
        foreach (var element in new FrameworkElement[] { AuthBadge, AuthStatus, PotStatus, RefreshCookieButton })
            if (element.Parent is Panel parent) parent.Children.Remove(element);
        var cookie = new Controls.WrapPanel { HorizontalSpacing = 10, VerticalSpacing = 4 };
        cookie.Children.Add(AuthBadge);
        cookie.Children.Add(AuthStatus);
        var form = new Grid { ColumnSpacing = 12, RowSpacing = 8 };
        form.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        form.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        form.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        form.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        var cookieLabel = new TextBlock { Text = "Cookie:", Style = (Style)Application.Current.Resources["VrfBodyTextStyle"] };
        var potLabel = new TextBlock { Text = "POT Provider:", Style = (Style)Application.Current.Resources["VrfBodyTextStyle"] };
        Grid.SetRow(potLabel, 1);
        Grid.SetColumn(cookie, 1);
        Grid.SetRow(PotStatus, 1);
        Grid.SetColumn(PotStatus, 1);
        form.Children.Add(cookieLabel);
        form.Children.Add(cookie);
        form.Children.Add(potLabel);
        form.Children.Add(PotStatus);
        var settingsButton = PageKit.Btn("在线视频设置...", async (_, _) => await OpenOptionsDialogAsync());
        var body = new StackPanel { Spacing = 12 };
        body.Children.Add(new TextBlock { Text = "访问与下载设置", Style = (Style)Application.Current.Resources["VrfSubsectionTitleStyle"] });
        body.Children.Add(form);
        body.Children.Add(PageKit.Row(RefreshCookieButton, settingsButton));
        var card = new Border { Style = (Style)Application.Current.Resources["VrfCardStyle"], Child = body };
        var frame = new Grid { Padding = new Thickness(16, 4, 16, 16) };
        frame.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star), MaxWidth = (double)Application.Current.Resources["VrfSettingsMaxWidth"] });
        frame.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        frame.Children.Add(card);
        return new ScrollViewer { Content = frame, VerticalScrollBarVisibility = ScrollBarVisibility.Auto, HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled, HorizontalScrollMode = ScrollMode.Disabled };
    }

    /// <summary>
    /// "在线视频设置...": the dialog of Qt (保存 / 取消). The options are this page's own controls, parked on the page and shown in the dialog while it is open;
    /// "保存" keeps the dialog open when the host refuses a value (the reason is shown under the form), "取消" drops what was typed.
    /// </summary>
    private async Task OpenOptionsDialogAsync()
    {
        if (_optionsDialog is not null || XamlRoot is null) return;
        OptionsParking.Children.Remove(TabOptions);
        TabOptions.Visibility = Visibility.Visible;
        TabOptions.MaxHeight = Math.Max(240, XamlRoot.Size.Height - 220);
        var dialog = HostUi.CreateDialog(XamlRoot, "在线视频设置", TabOptions, primary: "保存", close: "取消");
        dialog.HorizontalContentAlignment = HorizontalAlignment.Stretch;
        dialog.PrimaryButtonClick += async (_, args) =>
        {
            var deferral = args.GetDeferral();
            try
            {
                await SaveOptionsAsync();
                args.Cancel = AuthChanged() || CollectOptionChanges().Count > 0 || OptionsError.Visibility == Visibility.Visible;
            }
            finally { deferral.Complete(); }
        };
        _optionsDialog = dialog;
        try { await dialog.ShowAsync(); }
        catch (Exception ex) { Say($"无法打开在线视频设置：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
        finally
        {
            dialog.Content = null;
            OnRevertOptionsClick(this, new RoutedEventArgs());
            TabOptions.Visibility = Visibility.Collapsed;
            OptionsParking.Children.Add(TabOptions);
            _optionsDialog = null;
        }
    }

    /// <summary>Return the cached page to its workflow without replacing the controls or losing settings drafts.</summary>
    public void ShowWorkspace()
    {
        if (!_showingSettings) return;
        Content = null;
        _showingSettings = false;
        Content = Root;
        ApplyWorkspaceLayout(WorkspaceGrid.ActualWidth);
    }

    public void DeactivateSettings() => ShowWorkspace();

    private void OnWorkspaceSizeChanged(object sender, SizeChangedEventArgs e)
    {
        if (!_ready || _showingSettings) return;
        ApplyWorkspaceLayout(e.NewSize.Width);
    }

    /// <summary>
    /// The right region's width is what decides details | queue (Qt measures the content splitter, not the page): the workspace minus the
    /// source pane and its divider, or the whole workspace while the source pane is a drawer.
    /// </summary>
    private WorkspaceFacts ComputeFacts(double workspaceWidth)
    {
        var narrow = workspaceWidth < SourceCompactWidth;
        var source = narrow ? 0 : Math.Clamp(_sourcePaneWidth, SourcePaneMin, SourcePaneMax);
        var right = Math.Max(0, workspaceWidth - (narrow ? 0 : source + SourceDividerWidth));
        return new WorkspaceFacts(narrow, source, right, right >= DetailsQueueWidth);
    }

    private void ApplyWorkspaceLayout(double width)
    {
        if (!_ready || width <= 0) return;
        _workspaceWidth = width;
        var facts = ComputeFacts(width);
        var narrow = facts.SourceNarrow;
        if (narrow != _sourceNarrow) _sourceDrawerOpen = false;
        _sourceNarrow = narrow;
        _facts = facts;
        SourceToggle.Visibility = narrow ? Visibility.Visible : Visibility.Collapsed;
        SourceDividerColumn.Width = new GridLength(narrow ? 0 : SourceDividerWidth);
        SourceGrip.Visibility = narrow ? Visibility.Collapsed : Visibility.Visible;
        SourceColumn.Width = new GridLength(facts.SourceWidth);
        Grid.SetColumnSpan(SourcePane, narrow ? 3 : 1);
        SourcePane.HorizontalAlignment = narrow ? HorizontalAlignment.Left : HorizontalAlignment.Stretch;
        if (narrow)
        {
            SourcePane.Width = Math.Max(SourcePaneMin, Math.Min(300, width - 48));
            SourcePane.Background = ThemeBrush("VrfAppBackgroundBrush");
            InputPane.Background = ThemeBrush("VrfSurfaceBrush");
            SourcePane.BorderBrush = ThemeBrush("VrfLineBrush");
            SourcePane.BorderThickness = new Thickness(0, 0, 1, 0);
            SourcePane.CornerRadius = new CornerRadius(12, 0, 0, 12);
            SourcePane.Visibility = _sourceDrawerOpen ? Visibility.Visible : Visibility.Collapsed;
        }
        else
        {
            SourcePane.ClearValue(WidthProperty);
            SourcePane.Background = null;
            InputPane.Background = null;
            SourcePane.BorderThickness = new Thickness(0);
            SourcePane.CornerRadius = new CornerRadius(0);
            SourcePane.Visibility = Visibility.Visible;
        }
        SourceScrim.Visibility = narrow && _sourceDrawerOpen ? Visibility.Visible : Visibility.Collapsed;
        ArrangeDetailsQueue();
    }

    /// <summary>Applies <see cref="_facts"/> to the right region: side by side (tabs hidden, draggable 320:560) or one view chosen by the header tabs.</summary>
    private void ArrangeDetailsQueue()
    {
        if (Tabs is null) return;
        var beside = _facts.QueueBeside;
        var leavingBeside = _queueBeside && !beside;
        _queueBeside = beside;
        if (leavingBeside)
        {
            if (FocusWithin(TabQueue)) Tabs.SelectedIndex = 1;
            else if (FocusWithin(TabParse)) Tabs.SelectedIndex = 0;
        }
        TabBar.Visibility = _queueBeside ? Visibility.Collapsed : Visibility.Visible;
        DetailsColumn.Width = new GridLength(_queueBeside ? _detailsShare : 1, GridUnitType.Star);
        DetailsDividerColumn.Width = new GridLength(_queueBeside ? 5 : 0);
        QueueColumn.Width = _queueBeside ? new GridLength(1 - _detailsShare, GridUnitType.Star) : new GridLength(0);
        DetailsQueueGrip.Visibility = _queueBeside ? Visibility.Visible : Visibility.Collapsed;
        Grid.SetColumn(TabQueue, _queueBeside ? 2 : 0);
        TabParse.Visibility = _queueBeside || Tabs.SelectedIndex == 0 ? Visibility.Visible : Visibility.Collapsed;
        TabQueue.Visibility = _queueBeside || Tabs.SelectedIndex == 1 ? Visibility.Visible : Visibility.Collapsed;
        if (TabQueue.Visibility != Visibility.Visible) _filterDrawerOpen = false;
        ApplyFilterDrawer();
    }

    private Brush ThemeBrush(string key) =>
        TokenRegistry.Get(key, ActualTheme == ElementTheme.Dark ? "Dark" : "Light") ?? (Brush)Application.Current.Resources[key];

    private bool FocusWithin(DependencyObject parent)
    {
        if (XamlRoot is null) return false;
        for (var node = FocusManager.GetFocusedElement(XamlRoot) as DependencyObject; node is not null; node = VisualTreeHelper.GetParent(node))
            if (ReferenceEquals(node, parent)) return true;
        return false;
    }

    private void SetSourceDrawer(bool open)
    {
        if (!_sourceNarrow) return;
        _sourceDrawerOpen = open;
        if (open) _filterDrawerOpen = false;
        ApplyWorkspaceLayout(_workspaceWidth);
        if (open)
        {
            if (_results.Count == 0) UrlBox.Focus(FocusState.Programmatic);
            else ResultList.Focus(FocusState.Programmatic);
        }
        else SourceToggle.Focus(FocusState.Programmatic);
    }

    private void OnSourceToggleClick(object sender, RoutedEventArgs e) => SetSourceDrawer(!_sourceDrawerOpen);
    private void OnSourceScrimTapped(object sender, TappedRoutedEventArgs e) => SetSourceDrawer(false);

    private void ApplyFilterDrawer()
    {
        var open = _filterDrawerOpen && TabQueue.Visibility == Visibility.Visible && !_showingSettings;
        FilterPane.Visibility = FilterScrim.Visibility = open ? Visibility.Visible : Visibility.Collapsed;
        FilterPane.Width = Math.Max(180, Math.Min(220, TabQueue.ActualWidth - 48));
        FilterPane.Background = ThemeBrush("VrfAppBackgroundBrush");
        FilterPaneInner.Background = ThemeBrush("VrfSurfaceBrush");
    }

    private void SetFilterDrawer(bool open)
    {
        _filterDrawerOpen = open;
        if (open && _sourceDrawerOpen) SetSourceDrawer(false);
        ApplyFilterDrawer();
        if (open) StateFilterBox.Focus(FocusState.Programmatic);
        else QueueFilterButton.Focus(FocusState.Programmatic);
    }

    private void OnQueueFilterClick(object sender, RoutedEventArgs e) => SetFilterDrawer(!_filterDrawerOpen);
    private void OnFilterScrimTapped(object sender, TappedRoutedEventArgs e) => SetFilterDrawer(false);
    private void OnCloseFilterClick(object sender, RoutedEventArgs e) => SetFilterDrawer(false);

    private void FocusLinks()
    {
        if (_showingSettings) return;
        Tabs.SelectedIndex = 0;
        if (_sourceNarrow) SetSourceDrawer(true);
        UrlBox.Focus(FocusState.Programmatic);
    }

    private void FocusQueueSearch()
    {
        if (_showingSettings) return;
        Tabs.SelectedIndex = 1;
        if (_sourceDrawerOpen) SetSourceDrawer(false);
        if (_filterDrawerOpen) SetFilterDrawer(false);
        SearchBox.Focus(FocusState.Programmatic);
        SearchBox.SelectAll();
    }

    private void OnPageKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key == VirtualKey.Escape)
        {
            if (_sourceDrawerOpen) { SetSourceDrawer(false); e.Handled = true; }
            else if (_filterDrawerOpen) { SetFilterDrawer(false); e.Handled = true; }
        }
        else if (_showingSettings && e.Key == VirtualKey.S &&
                 Microsoft.UI.Input.InputKeyboardSource.GetKeyStateForCurrentThread(VirtualKey.Control).HasFlag(Windows.UI.Core.CoreVirtualKeyStates.Down))
        {
            if (OptionsBar.CanSave) OnSaveOptionsClick(sender, e);
            e.Handled = true;
        }
    }

    /// <summary>Wide queue: filter, search, sort and select-all in one row; narrow: the search takes its own line below.</summary>
    private void OnQueueContentSizeChanged(object sender, SizeChangedEventArgs e)
    {
        var compact = e.NewSize.Width < 520;
        Grid.SetRow(SearchBox, compact ? 1 : 0);
        Grid.SetColumn(SearchBox, compact ? 0 : 1);
        Grid.SetColumnSpan(SearchBox, compact ? 4 : 1);
        Grid.SetColumn(SortBox, compact ? 1 : 2);
    }

    private void OnDetailsSizeChanged(object sender, SizeChangedEventArgs e)
    {
        var stacked = e.NewSize.Width < 460;
        Grid.SetRow(DetailInfo, stacked ? 1 : 0);
        Grid.SetColumn(DetailInfo, stacked ? 0 : 1);
        Grid.SetColumnSpan(DetailInfo, stacked ? 2 : 1);
    }

    private async void OnPasteAddClick(object sender, RoutedEventArgs e) => await PasteLinksAsync(replace: false);
    private async void OnPasteReplaceClick(object sender, RoutedEventArgs e) => await PasteLinksAsync(replace: true);

    private async Task PasteLinksAsync(bool replace)
    {
        try
        {
            var clipboard = Clipboard.GetContent();
            if (!clipboard.Contains(StandardDataFormats.Text)) return;
            var text = (await clipboard.GetTextAsync()).Trim();
            if (text.Length == 0 || _parsing) return;
            var current = UrlBox.Text;
            UrlBox.Text = replace || current.Length == 0 ? text : current + (current.EndsWith('\n') ? string.Empty : "\n") + text;
            UrlBox.Focus(FocusState.Programmatic);
            UrlBox.SelectionStart = UrlBox.Text.Length;
        }
        catch (Exception ex) { Say($"无法读取剪贴板：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
    }

    private async void OnQueueClick(object sender, RoutedEventArgs e)
    {
        if (_parametersDialog is not null || ResultList.SelectedItem is not OnlineResultItem { Success: true } result) return;
        _parameterResultId = result.Id;
        _parameterMode = null;
        ParameterTitleText.Text = DetailTitle.Text;
        ParameterParking.Children.Remove(DownloadParameters);
        var scroll = new ScrollViewer
        {
            Content = DownloadParameters,
            MaxHeight = Math.Max(180, Math.Min(500, XamlRoot.Size.Height - 220)),
            VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
            HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled,
            HorizontalScrollMode = ScrollMode.Disabled,
        };
        // Qt's four actions: 下载并加入队列 / 下载并立即转录 (accent) here, the online-caption action next to its track choice.
        var dialog = HostUi.CreateDialog(XamlRoot, "下载参数", scroll, primary: "下载并加入队列", secondary: "下载并立即转录", close: "取消");
        dialog.SecondaryButtonStyle = (Style)Application.Current.Resources["VrfAccentButtonStyle"];
        dialog.Resources["ContentDialogMaxWidth"] = 760.0;
        DownloadParameters.Width = Math.Max(320, Math.Min(640, XamlRoot.Size.Width - 120));
        dialog.HorizontalContentAlignment = HorizontalAlignment.Stretch;
        dialog.PrimaryButtonClick += (_, args) => { if (ValidateParameters()) _parameterMode = "queue"; else args.Cancel = true; };
        dialog.SecondaryButtonClick += (_, args) => { if (ValidateParameters()) _parameterMode = "transcribe"; else args.Cancel = true; };
        _parametersDialog = dialog;
        UpdateAvailability();
        var outcome = ContentDialogResult.None;
        try { outcome = await dialog.ShowAsync(); }
        catch (Exception ex) { Say($"无法打开下载参数：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
        finally
        {
            dialog.Content = null;
            scroll.Content = null;
            ParameterParking.Children.Add(DownloadParameters);
            _parametersDialog = null;
            UpdateAvailability();
        }
        var sameResult = (ResultList.SelectedItem as OnlineResultItem)?.Id == _parameterResultId;
        _parameterResultId = null;
        var mode = _parameterMode;
        _parameterMode = null;
        if (mode is not null && sameResult) await EnqueueAsync(mode);
    }

    private void OnSubtitleDownloadClick(object sender, RoutedEventArgs e)
    {
        if (_parametersDialog is null || !ValidateParameters()) return;
        if (SubtitleBox.SelectedItem is not ChoiceItem) { ParameterNoticeText.Text = "该视频没有可下载的在线字幕。"; return; }
        _parameterMode = "subtitle";
        _parametersDialog.Hide();
    }

    /// <summary>The Qt dialog's checks before it accepts: a downloadable selection and an absolute output folder that is not a file.</summary>
    private bool ValidateParameters()
    {
        var output = OutputBox.Text.Trim();
        var message = !_selectionOk ? "请选择可用的下载格式。"
            : output.Length == 0 ? "请选择输出目录。"
            : !System.IO.Path.IsPathFullyQualified(output) ? "输出目录必须是绝对路径。"
            : System.IO.File.Exists(output) ? "输出目录不是一个目录。"
            : null;
        ParameterNoticeText.Text = message ?? string.Empty;
        return message is null;
    }
}
