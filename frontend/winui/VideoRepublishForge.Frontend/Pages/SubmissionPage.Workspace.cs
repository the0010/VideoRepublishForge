using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Shapes;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using static VideoRepublishForge.Frontend.Infrastructure.PageKit;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// The Qt-aligned workspace: entries | current entry | queue. The right area switches using the page header when it cannot fit both
/// panes. Only entries become a drawer below 760; the current entry's summary and bottom commands stay outside its scrolling form.
/// </summary>
public sealed partial class SubmissionPage
{
    private enum Drawer { None, Entries }

    private SubmissionLayoutMode _mode = SubmissionLayoutMode.Wide;
    private Drawer _drawer;
    private bool _queueSelected;
    private double _entryPaneWidth = SubmissionLayout.EntriesWidth, _queuePaneWidth = SubmissionLayout.QueueWidth;

    private Grid _work = null!;
    private ColumnDefinition _entryColumn = null!, _formColumn = null!, _queueColumn = null!;
    private Rectangle _entryLine = null!, _queueLine = null!, _scrim = null!;
    private Border _entryDivider = null!, _queueDivider = null!;
    private Border _entryPane = null!, _queuePane = null!;
    private Grid _entryInner = null!, _queueInner = null!, _centerPane = null!;
    private ToggleButton _entriesToggle = null!;
    private readonly TextBlock _entryCountHead = Section("稿件");
    private readonly TextBlock _emptyEntries = Muted("还没有稿件。");
    private readonly TextBlock _queueHead = Section("投稿队列");
    private readonly TextBlock _queueSummary = Body();
    private readonly TextBlock _queueCheckNote = new() { TextWrapping = TextWrapping.Wrap, Visibility = Visibility.Collapsed };
    private readonly TextBlock _draftHead = Section("草稿");
    private StackPanel _draftSection = null!;
    private EmptyState _emptyTasks = null!;
    private Grid _bar = null!;
    private readonly TextBlock _statusSummary = Body(), _statusDetail = Muted();
    private readonly ProgressBar _submitProgress = new() { Minimum = 0, Maximum = 100, Visibility = Visibility.Collapsed };
    private StackPanel _statusText = null!;
    private WrapPanel _commandActions = null!;
    private Button _locateIssue = null!, _saveDraft = null!, _submit = null!;
    private Button _addEntryButton = null!, _removeEntryButton = null!, _deleteDraftButton = null!;

    private Brush ThemeBrush(string key) =>
        TokenRegistry.Get(key, ActualTheme == ElementTheme.Dark ? "Dark" : "Light") ?? (Brush)Application.Current.Resources[key];

    private FrameworkElement BuildWorkspace()
    {
        _formEmpty = new EmptyState
        {
            LineKind = "Film", Message = "还没有稿件", Hint = "添加本地视频；在线视频下载完成后也会自动出现在这里。", ActionText = "添加视频…",
        };
        _formEmpty.ActionClick += async (_, _) => await AddVideosAsync();
        var form = BuildForm();

        // ---- entries pane (left)
        _addEntryButton = Btn("添加视频…", async (_, _) => await AddVideosAsync(), icon: "Add");
        _entryInner = new Grid { Padding = new Thickness(10, 10, 10, 10), RowSpacing = 8 };
        _entryInner.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        _entryInner.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
        _entryInner.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        var entryHead = new Grid { ColumnSpacing = 8 };
        entryHead.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        entryHead.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        _entryCountHead.VerticalAlignment = VerticalAlignment.Center;
        Grid.SetColumn(_addEntryButton, 1);
        entryHead.Children.Add(_entryCountHead); entryHead.Children.Add(_addEntryButton);
        var entryBody = new Grid();
        entryBody.Children.Add(_entryList);
        _emptyEntries.Margin = new Thickness(8); _emptyEntries.IsHitTestVisible = false;
        entryBody.Children.Add(_emptyEntries);
        Grid.SetRow(entryBody, 1);
        Grid.SetRow(_removeEntryButton, 2);
        _entryInner.Children.Add(entryHead); _entryInner.Children.Add(entryBody); _entryInner.Children.Add(_removeEntryButton);
        _entryPane = new Border { Child = _entryInner };

        // ---- content (middle): what is being edited, the form
        _entryHeader.TextTrimming = TextTrimming.CharacterEllipsis; _entryHeader.TextWrapping = TextWrapping.NoWrap;
        _entrySubline.TextTrimming = TextTrimming.CharacterEllipsis; _entrySubline.TextWrapping = TextWrapping.NoWrap;
        _entryOtherTitle.TextTrimming = TextTrimming.CharacterEllipsis; _entryOtherTitle.TextWrapping = TextWrapping.NoWrap;
        _entriesToggle = new ToggleButton { Content = IconText("BulletedList", "稿件") };
        _entriesToggle.Click += (_, _) => SetDrawer(_entriesToggle.IsChecked == true ? Drawer.Entries : Drawer.None);
        var moreMenu = new MenuFlyout();
        var validate = new MenuFlyoutItem { Text = "校验（含文件检查）", Icon = IconBinding.Glyph("CheckMark") };
        validate.Click += async (_, _) => await ValidateAsync();
        var copyAll = new MenuFlyoutItem { Text = "全部复制", Icon = IconBinding.Glyph("Copy") };
        copyAll.Click += (_, _) => CopyAll();
        var reload = new MenuFlyoutItem { Text = "重新载入稿件（放弃未保存的输入）", Icon = IconBinding.Glyph("Refresh") };
        reload.Click += async (_, _) => await ReloadCurrentAsync();
        moreMenu.Items.Add(validate); moreMenu.Items.Add(copyAll); moreMenu.Items.Add(new MenuFlyoutSeparator()); moreMenu.Items.Add(reload);
        var more = new DropDownButton { Content = IconText("More", "更多"), Flyout = moreMenu };
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(more, "当前稿件的更多操作");
        var titleRow = new Grid { ColumnSpacing = 8 };
        titleRow.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        titleRow.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        titleRow.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        _entryHeader.VerticalAlignment = VerticalAlignment.Center;
        Grid.SetColumn(_entryHeader, 1); Grid.SetColumn(more, 2);
        titleRow.Children.Add(_entriesToggle); titleRow.Children.Add(_entryHeader); titleRow.Children.Add(more);
        var subline = new Grid { ColumnSpacing = 16 };
        subline.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        subline.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        Grid.SetColumn(_entryOtherTitle, 1);
        subline.Children.Add(_entrySubline); subline.Children.Add(_entryOtherTitle);
        var contentHead = new StackPanel { Padding = new Thickness(16, 10, 16, 10), Spacing = 2 };
        contentHead.Children.Add(titleRow); contentHead.Children.Add(subline);
        _centerPane = new Grid();
        _centerPane.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        _centerPane.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        _centerPane.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
        _centerPane.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        _centerPane.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        var formHost = new Grid();
        formHost.Children.Add(form); formHost.Children.Add(_formEmpty);
        Grid.SetRow(formHost, 2);
        var summaryDivider = Divider(); Grid.SetRow(summaryDivider, 1);
        var commandDivider = Divider(); Grid.SetRow(commandDivider, 3);
        _centerPane.Children.Add(contentHead); _centerPane.Children.Add(summaryDivider); _centerPane.Children.Add(formHost); _centerPane.Children.Add(commandDivider);
        _centerPane.GotFocus += (_, _) => RememberWorkspaceView(false);

        // ---- queue pane (right)
        _queueInner = new Grid { Padding = new Thickness(10, 10, 10, 10), RowSpacing = 8 };
        for (var i = 0; i < 4; i++) _queueInner.RowDefinitions.Add(new RowDefinition { Height = i == 2 ? new GridLength(1, GridUnitType.Star) : GridLength.Auto });
        var queueHead = new Grid { ColumnSpacing = 8 };
        queueHead.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        queueHead.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        _queueHead.VerticalAlignment = VerticalAlignment.Center;
        var clear = Subtle("清除已结束", async (_, _) => await ClearFinishedAsync());
        ToolTipService.SetToolTip(clear, "只清除记录；结果待核对的任务会保留");
        Grid.SetColumn(clear, 1);
        queueHead.Children.Add(_queueHead); queueHead.Children.Add(clear);
        _queueSummary.Visibility = Visibility.Collapsed;
        _queueCheckNote.Style = (Style)Application.Current.Resources["VrfWarningTextStyle"];
        _queueCheckNote.Text = "有任务的投稿结果未知（待核对）：请先到 B 站创作中心确认是否已发布，再决定要不要重新投稿。";
        var summaryStack = new StackPanel { Spacing = 4 };
        summaryStack.Children.Add(_queueSummary); summaryStack.Children.Add(_queueCheckNote);
        Grid.SetRow(summaryStack, 1);
        _emptyTasks = new EmptyState { LineKind = "Send", Message = "暂无投稿任务", Hint = "准备好稿件后，点表单底部的“加入投稿队列”。" };
        var taskBody = new Grid();
        taskBody.Children.Add(_taskList); taskBody.Children.Add(_emptyTasks);
        Grid.SetRow(taskBody, 2);
        _draftSection = new StackPanel { Spacing = 8, Visibility = Visibility.Collapsed };
        _draftSection.Children.Add(Divider());
        _draftSection.Children.Add(_draftHead);
        _draftSection.Children.Add(_draftList);
        _draftSection.Children.Add(Row(Btn("载入所选草稿", async (_, _) => await LoadDraftAsync()), _deleteDraftButton));
        Grid.SetRow(_draftSection, 3);
        _queueInner.Children.Add(queueHead); _queueInner.Children.Add(summaryStack); _queueInner.Children.Add(taskBody); _queueInner.Children.Add(_draftSection);
        _queuePane = new Border { Child = _queueInner };
        _queuePane.GotFocus += (_, _) => RememberWorkspaceView(true);

        // ---- the three panes in one surface
        _entryColumn = new ColumnDefinition { Width = new GridLength((double)Application.Current.Resources["VrfPaneWidth"]) };
        _queueColumn = new ColumnDefinition { Width = new GridLength((double)Application.Current.Resources["VrfQueuePaneWidth"]) };
        _formColumn = new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) };
        _work = new Grid();
        _work.ColumnDefinitions.Add(_entryColumn);
        _work.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        _work.ColumnDefinitions.Add(_formColumn);
        _work.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        _work.ColumnDefinitions.Add(_queueColumn);
        _entryLine = new Rectangle { Width = 1, HorizontalAlignment = HorizontalAlignment.Center };
        _queueLine = new Rectangle { Width = 1, HorizontalAlignment = HorizontalAlignment.Center };
        _entryDivider = new Border { Width = SubmissionLayout.SplitterWidth, Background = new SolidColorBrush(Microsoft.UI.Colors.Transparent), Child = _entryLine };
        _queueDivider = new Border { Width = SubmissionLayout.SplitterWidth, Background = new SolidColorBrush(Microsoft.UI.Colors.Transparent), Child = _queueLine };
        Grid.SetColumn(_entryDivider, 1); Grid.SetColumn(_queueDivider, 3);
        Grid.SetColumn(_centerPane, 2);
        Grid.SetColumn(_queuePane, 4);
        _scrim = new Rectangle { Fill = new SolidColorBrush(Microsoft.UI.Colors.Transparent), Visibility = Visibility.Collapsed };
        Grid.SetColumnSpan(_scrim, 5);
        _scrim.Tapped += (_, _) => SetDrawer(Drawer.None);
        _work.Children.Add(_entryPane); _work.Children.Add(_entryDivider); _work.Children.Add(_centerPane);
        _work.Children.Add(_queueDivider); _work.Children.Add(_queuePane); _work.Children.Add(_scrim);
        BindPaneResize(_entryDivider, entries: true);
        BindPaneResize(_queueDivider, entries: false);
        _work.SizeChanged += (_, e) =>
        {
            ApplyLayout(e.NewSize.Width);
        };
        _work.KeyDown += (_, e) =>
        {
            if (e.Key == Windows.System.VirtualKey.Escape && _drawer != Drawer.None) { SetDrawer(Drawer.None); e.Handled = true; }
        };
        ActualThemeChanged += (_, _) => { ApplyLayout(_work.ActualWidth); ApplyFieldStates(); RebuildChips(); };

        var surface = new Border { Style = (Style)Application.Current.Resources["VrfSurfaceStyle"], Padding = new Thickness(0), Child = _work };

        // ---- the command bar: what is saved and whether the entry can go, then the two commands
        _locateIssue = Btn("查看问题", (_, _) => FocusNextIssue());
        _locateIssue.Visibility = Visibility.Collapsed;
        _saveDraft = Btn("保存草稿", async (_, _) => await SaveDraftAsync(), icon: "Save");
        ToolTipService.SetToolTip(_saveDraft, KeyboardMap.Hint("把当前稿件保存为草稿（与 Qt 前端共用）", KeyChords.Save));
        _submit = Btn("加入投稿队列", async (_, _) => await SubmitAsync(), accent: true);
        ToolTipService.SetToolTip(_submit, KeyboardMap.Hint("校验后弹出确认，确认后加入投稿队列", KeyChords.Submit));
        _statusText = new StackPanel { Spacing = 2, VerticalAlignment = VerticalAlignment.Center };
        _statusText.Children.Add(_statusSummary); _statusText.Children.Add(_statusDetail);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetLiveSetting(_statusSummary, Microsoft.UI.Xaml.Automation.Peers.AutomationLiveSetting.Polite);
        _commandActions = Row(_locateIssue, _saveDraft, _submit);
        _bar = new Grid { Padding = new Thickness(12, 8, 12, 10), ColumnSpacing = 12 };
        _bar.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        _bar.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        for (var i = 0; i < 3; i++) _bar.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        Grid.SetColumnSpan(_submitProgress, 2);
        Grid.SetRow(_statusText, 1);
        _bar.Children.Add(_submitProgress); _bar.Children.Add(_statusText); _bar.Children.Add(_commandActions);
        _bar.SizeChanged += (_, e) => ApplyCommandLayout(e.NewSize.Width);
        Grid.SetRow(_bar, 4);
        _centerPane.Children.Add(_bar);
        ApplyLayout(double.NaN);
        UpdateWorkspaceCounts();
        return surface;
    }

    // ---- layout and drawers ------------------------------------------------------------------
    private void SetDrawer(Drawer drawer)
    {
        _drawer = drawer;
        ApplyLayout(_work.ActualWidth);
    }

    private void RememberWorkspaceView(bool queue)
    {
        if (_mode != SubmissionLayoutMode.Wide) return;
        _queueSelected = queue;
        _workspaceViews.SelectedItem = _workspaceViews.Items[queue ? 1 : 0];
    }

    private void ShowWorkspaceView(bool queue)
    {
        _queueSelected = queue;
        if (queue) _drawer = Drawer.None;
        if (!ReferenceEquals(_workspaceViews.SelectedItem, _workspaceViews.Items[queue ? 1 : 0]))
            _workspaceViews.SelectedItem = _workspaceViews.Items[queue ? 1 : 0];
        ApplyLayout(_work.ActualWidth);
    }

    private void ApplyLayout(double width)
    {
        var paneWidth = _entryPaneWidth;
        var queueWidth = _queuePaneWidth;
        var mode = SubmissionLayout.ModeFor(width, paneWidth + _entryDivider.Width);
        if (mode != _mode) { _mode = mode; _drawer = Drawer.None; }
        var entriesDocked = SubmissionLayout.EntriesDocked(_mode);
        var queueDocked = SubmissionLayout.QueueDocked(_mode);
        var showForm = SubmissionLayout.FormVisible(_mode, _queueSelected);
        var showQueue = SubmissionLayout.QueueVisible(_mode, _queueSelected);
        _entryColumn.Width = new GridLength(entriesDocked ? paneWidth : 0);
        _formColumn.Width = showForm ? new GridLength(1, GridUnitType.Star) : new GridLength(0);
        _queueColumn.Width = queueDocked ? new GridLength(queueWidth) : showQueue ? new GridLength(1, GridUnitType.Star) : new GridLength(0);
        _centerPane.Visibility = showForm ? Visibility.Visible : Visibility.Collapsed;
        _queuePane.Visibility = showQueue ? Visibility.Visible : Visibility.Collapsed;
        _entryDivider.Visibility = entriesDocked ? Visibility.Visible : Visibility.Collapsed;
        _queueDivider.Visibility = queueDocked ? Visibility.Visible : Visibility.Collapsed;
        _entryLine.Fill = _queueLine.Fill = ThemeBrush("VrfLineBrush");
        ArrangePane(_entryPane, _entryInner, entriesDocked, HorizontalAlignment.Left, 0, _drawer == Drawer.Entries, paneWidth, width);
        _scrim.Visibility = _drawer == Drawer.Entries && !entriesDocked ? Visibility.Visible : Visibility.Collapsed;
        Canvas.SetZIndex(_scrim, 2);
        _entriesToggle.Visibility = entriesDocked ? Visibility.Collapsed : Visibility.Visible;
        _workspaceViews.Visibility = queueDocked ? Visibility.Collapsed : Visibility.Visible;
        _entriesToggle.IsChecked = _drawer == Drawer.Entries;
    }

    private void BindPaneResize(Border grip, bool entries)
    {
        var dragging = false;
        var startX = 0.0;
        var startWidth = 0.0;
        ToolTipService.SetToolTip(grip, entries ? "拖动调整稿件列表宽度" : "拖动调整投稿队列宽度");
        grip.PointerPressed += (_, e) =>
        {
            var point = e.GetCurrentPoint(_work);
            if (!point.Properties.IsLeftButtonPressed) return;
            startX = point.Position.X;
            startWidth = entries ? _entryPaneWidth : _queuePaneWidth;
            dragging = grip.CapturePointer(e.Pointer);
            e.Handled = dragging;
        };
        grip.PointerMoved += (_, e) =>
        {
            if (!dragging) return;
            var delta = e.GetCurrentPoint(_work).Position.X - startX;
            if (entries)
                _entryPaneWidth = Math.Clamp(startWidth + delta, (double)Application.Current.Resources["VrfPaneMinWidth"], (double)Application.Current.Resources["VrfPaneMaxWidth"]);
            else
                _queuePaneWidth = Math.Clamp(startWidth - delta, 260, Math.Max(260, _work.ActualWidth - _entryPaneWidth - 360 - SubmissionLayout.SplitterWidth * 2));
            ApplyLayout(_work.ActualWidth);
            e.Handled = true;
        };
        grip.PointerReleased += (_, e) => { dragging = false; grip.ReleasePointerCapture(e.Pointer); };
        grip.PointerCaptureLost += (_, _) => dragging = false;
    }

    /// <summary>A docked pane sits in its column; a drawer covers the form from its side and needs an opaque base under the translucent surface.</summary>
    private void ArrangePane(Border pane, Grid inner, bool docked, HorizontalAlignment side, int column, bool open, double target, double workWidth)
    {
        if (docked)
        {
            Grid.SetColumn(pane, column);
            Grid.SetColumnSpan(pane, 1);
            pane.HorizontalAlignment = HorizontalAlignment.Stretch;
            pane.ClearValue(WidthProperty);
            pane.Background = null; inner.Background = null;
            pane.BorderThickness = new Thickness(0);
            pane.CornerRadius = new CornerRadius(0);
            Canvas.SetZIndex(pane, 0);
            pane.Visibility = Visibility.Visible;
            return;
        }
        Grid.SetColumn(pane, 0);
        Grid.SetColumnSpan(pane, 5);
        pane.HorizontalAlignment = side;
        pane.Width = double.IsNaN(workWidth) || workWidth <= 0 ? target : Math.Max(220, Math.Min(target, workWidth - 48));
        pane.Background = ThemeBrush("VrfAppBackgroundBrush");
        inner.Background = ThemeBrush("VrfSurfaceBrush");
        pane.BorderBrush = ThemeBrush("VrfLineBrush");
        var left = side == HorizontalAlignment.Left;
        pane.BorderThickness = left ? new Thickness(0, 0, 1, 0) : new Thickness(1, 0, 0, 0);
        pane.CornerRadius = left ? new CornerRadius(12, 0, 0, 12) : new CornerRadius(0, 12, 12, 0);
        Canvas.SetZIndex(pane, 3);
        pane.Visibility = open ? Visibility.Visible : Visibility.Collapsed;
    }

    // ---- counts and the command bar -------------------------------------------------------------
    private void UpdateWorkspaceCounts()
    {
        _entryCountHead.Text = SubmissionEntryText.Heading(_entries.Count);
        _emptyEntries.Visibility = _entries.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        _removeEntryButton.IsEnabled = _currentId is not null;
        _entriesToggle.Content = IconText("BulletedList", SubmissionEntryText.Heading(_entries.Count));
        _workspaceViews.Items[1].Text = $"投稿队列 · {_tasks.Count}";
        UpdateCommandBar();
    }

    private void UpdateCommandBar()
    {
        if (_bar is null) return;
        var hasEntry = _currentId is not null && _current.ValueKind == System.Text.Json.JsonValueKind.Object;
        var submit = _submitBusy ? SubmissionFormText.SubmitBusy : SubmissionFormText.SubmitState(_errorCount, _warningCount, hasEntry);
        var issues = SubmissionFormText.IssueSummary(_errorCount, _hostIssueFields.Count);
        _statusSummary.Text = string.Join(" · ", new[] { submit, issues }.Where(part => part.Length > 0));
        _statusDetail.Text = hasEntry ? _autosave.StatusText : string.Empty;
        _statusDetail.Visibility = _statusDetail.Text.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        _statusDetail.Style = (Style)Application.Current.Resources[_autosave.IsProblem ? "VrfDangerTextStyle" : "VrfMutedTextStyle"];
        _submitProgress.Visibility = _submitBusy ? Visibility.Visible : Visibility.Collapsed;
        _submitProgress.IsIndeterminate = _submitBusy;
        _locateIssue.Visibility = hasEntry && _errorCount > 0 ? Visibility.Visible : Visibility.Collapsed;
        _saveDraft.IsEnabled = hasEntry && !_submitBusy;
        _submit.IsEnabled = hasEntry && !_submitBusy;
        _removeEntryButton.IsEnabled = _currentId is not null;
        ApplyCommandLayout(_bar.ActualWidth);
    }

    private void ApplyCommandLayout(double width)
    {
        if (width <= 0) return;
        // Match Qt: keep status and actions on one row while their natural widths fit, otherwise put actions below.
        var unconstrained = new Windows.Foundation.Size(double.PositiveInfinity, double.PositiveInfinity);
        _statusSummary.Measure(unconstrained);
        _commandActions.Measure(unconstrained);
        var stacked = width - _bar.Padding.Left - _bar.Padding.Right < _statusSummary.DesiredSize.Width + _commandActions.DesiredSize.Width + _bar.ColumnSpacing;
        Grid.SetColumnSpan(_statusText, stacked ? 2 : 1);
        Grid.SetRow(_commandActions, stacked ? 2 : 1);
        Grid.SetColumn(_commandActions, stacked ? 0 : 1);
        Grid.SetColumnSpan(_commandActions, stacked ? 2 : 1);
        _commandActions.HorizontalAlignment = HorizontalAlignment.Right;
        _commandActions.Margin = stacked ? new Thickness(0, 8, 0, 0) : new Thickness(0);
    }

    // ---- queue rows ---------------------------------------------------------------------------------
    private SubmissionTaskItem HookTask(SubmissionTaskItem item)
    {
        item.ActionRequested = (task, action) => _ = RunTaskActionAsync(task, action);
        item.MenuRequested = ShowTaskMenu;
        return item;
    }

    private void ShowTaskMenu(SubmissionTaskItem item, FrameworkElement anchor)
    {
        var menu = new MenuFlyout();
        foreach (var action in item.MenuActions)
        {
            if (action == TaskAction.Remove && menu.Items.Count > 0) menu.Items.Add(new MenuFlyoutSeparator());
            var entry = new MenuFlyoutItem { Text = SubmissionTaskText.ActionText(action), Icon = IconBinding.Glyph(SubmissionTaskText.ActionIcon(action)) };
            var chosen = action;
            entry.Click += async (_, _) => await RunTaskActionAsync(item, chosen);
            menu.Items.Add(entry);
        }
        if (menu.Items.Count > 0) menu.ShowAt(anchor);
    }

    private async Task RunTaskActionAsync(SubmissionTaskItem item, TaskAction action)
    {
        var id = item.Id;
        switch (action)
        {
            case TaskAction.Cancel: await CancelTaskAsync(id); break;
            case TaskAction.OpenArchive: await OpenLinkAsync(item.ArchiveUrl); break;
            case TaskAction.OpenSuspected: await OpenLinkAsync(item.SuspectedUrl); break;
            case TaskAction.OpenCreatorCenter: await OpenLinkAsync(SubmissionTaskText.CreatorCenterUrl); break;
            case TaskAction.LoadBack: await LoadBackAsync(id); break;
            case TaskAction.Resubmit: await ResubmitAsync(id); break;
            case TaskAction.Details: await ShowDetailsAsync(item); break;
            case TaskAction.Remove:
                await Guard(async () => ApplyState((await App.Bridge!.RequestAsync("submission.remove_task", new { task_id = id }, mutation: true)).Obj("state")));
                break;
        }
    }

    /// <summary>Only an https address leaves the app (the host gives complete addresses; none is built from a BV number here).</summary>
    private async Task OpenLinkAsync(string url)
    {
        if (!SubmissionTaskText.IsSafeArchiveUrl(url)) { Show(_notice, "没有可以打开的地址。", InfoBarSeverity.Warning); return; }
        try { await Windows.System.Launcher.LaunchUriAsync(new Uri(url)); }
        catch (Exception ex) { Show(_notice, $"无法打开浏览器：{ex.Message}", InfoBarSeverity.Error); }
    }

    private async Task CancelTaskAsync(string id)
    {
        if (!await ConfirmAsync(XamlRoot, "取消这个投稿任务？", "进行中的上传会被中止。若已进入最终提交阶段，稿件可能已被 B 站接收，结果会显示为“待核对”。", "取消任务")) return;
        // Cancelling must not be swallowed by the page's busy gate.
        await RunImmediate(async () => ApplyState((await App.Bridge!.RequestAsync("submission.cancel", new { task_id = id }, mutation: true)).Obj("state")),
            message => Show(_notice, message, InfoBarSeverity.Error), "无法取消投稿任务");
    }

    private async Task ClearFinishedAsync() =>
        await Guard(async () => ApplyState((await App.Bridge!.RequestAsync("submission.clear_finished", new { }, mutation: true)).Obj("state")));

    /// <summary>Loads a failed or cancelled task back into the form (the host command), so it can be edited before it is sent again.</summary>
    private async Task LoadBackAsync(string id)
    {
        if (_dirty && !await ApplyEditsAsync(false)) return;
        await Guard(async () =>
        {
            var reply = await App.Bridge!.RequestAsync("submission.task_to_entry", new { task_id = id }, mutation: true);
            ApplyState(reply.Obj("state"));
            var entry = reply.Str("entry_id");
            if (entry.Length > 0) _entryList.SelectedItem = _entries.FirstOrDefault(e => e.Id == entry);
            SetDrawer(Drawer.None);
            ShowWorkspaceView(false);
            Notify("submission-loadback", reply.Bool("already_open") ? "这个任务已经在稿件列表里，已切换过去。" : "已载回表单：修改后再点“加入投稿队列”。", InfoBarSeverity.Success);
        }, "无法载回表单");
    }

    private async Task ResubmitAsync(string id)
    {
        await Guard(async () =>
        {
            var result = await HostUi.RequestWithDecisionsAsync(XamlRoot, "submission.resubmit",
                decision => HostUi.Args(("task_id", id), ("decision_id", decision)), mutation: true, timeout: TimeSpan.FromSeconds(30));
            if (result is null) { Notify("submission-queued", "已取消，没有重新投稿。", InfoBarSeverity.Informational); return; }
            ApplyState(result.Value.Obj("state"));
            Notify("submission-queued", "已重新加入投稿队列。", InfoBarSeverity.Success);
        }, "无法重新确认");
    }

    private async Task ShowDetailsAsync(SubmissionTaskItem item)
    {
        var text = new TextBlock { Text = item.DetailsText, TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true };
        var dialog = HostUi.CreateDialog(XamlRoot, "任务详情", new ScrollViewer { Content = text, MaxHeight = 360 }, primary: "复制", close: "关闭");
        if (await dialog.ShowAsync() == ContentDialogResult.Primary) CopyText(item.DetailsText, "任务详情");
    }
}
