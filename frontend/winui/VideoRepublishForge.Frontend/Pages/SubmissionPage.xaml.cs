using System.Collections.ObjectModel;
using System.Text.Json;
using Microsoft.UI;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Shapes;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using static VideoRepublishForge.Frontend.Infrastructure.PageKit;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Video submission (bilibili). The host owns accounts, the form model, validation, drafts, LLM suggestions and
/// the upload queue; this page renders its snapshots and sends commands. A human edit always wins: the page only
/// sends the fields the user changed, an LLM suggestion is a candidate that is applied by the "adopt" buttons only,
/// and the final submit goes through the host's one-use confirmation. Cookies and the QR content are never here:
/// the QR code is painted from a module matrix the host computes.
/// <para>
/// The workspace is three panes (entries | form | queue); the right area uses header tabs when it cannot fit form and queue together,
/// and entries become a drawer below 760. The form saves itself 500 ms after the last edit (<see cref="SubmissionAutosave"/>).
/// This file holds the page's state, its snapshots and the account, defaults and template settings; the form is in SubmissionPage.Form.cs and the
/// layout, command bar and queue in SubmissionPage.Workspace.cs.
/// </para>
/// </summary>
public sealed partial class SubmissionPage : Page
{
    public event Action<string>? SettingsRouteRequested;
    private readonly InfoBar _notice = Notice();
    private Grid? _noticeOwner;
    private readonly SelectorBar _workspaceViews = new();
    private Grid _workspaceRoot = null!, _settingsRoot = null!;
    private readonly ContentControl _settingsContentHost = new() { HorizontalContentAlignment = HorizontalAlignment.Stretch, VerticalContentAlignment = VerticalAlignment.Stretch };
    private readonly Dictionary<string, UIElement> _settingsPanels = new();
    private string? _settingsRoute;
    private readonly ObservableCollection<SubmissionEntryItem> _entries = new();
    private readonly ObservableCollection<SubmissionTaskItem> _tasks = new();
    private readonly ObservableCollection<SubmissionDraftItem> _drafts = new();
    private readonly ListView _entryList = new() { SelectionMode = ListViewSelectionMode.Single };
    private readonly ListView _taskList = new() { SelectionMode = ListViewSelectionMode.None };
    private readonly ListView _draftList = new() { SelectionMode = ListViewSelectionMode.Single, MaxHeight = 170 };
    private readonly List<(string Code, string Label)> _languages = new();

    // entry form
    private readonly TextBlock _entryHeader = Section("请先添加视频");
    private readonly TextBlock _entrySubline = Muted();
    private readonly TextBlock _entryOtherTitle = Muted();
    private readonly TextBox _videoPath = Field("视频文件");
    private readonly TextBox _title = Field("标题");
    private readonly TextBlock _titleCount = Muted();
    private readonly TextBlock _titleMark = Muted();
    private readonly TextBox _desc = Field("简介", multiline: true);
    private readonly TextBlock _descCount = Muted();
    private readonly TextBlock _descMark = Muted();
    private readonly TextBox _tags = Field("标签（逗号分隔）");
    private readonly TextBlock _tagCount = Muted();
    private readonly WrapPanel _tagChips = new() { HorizontalSpacing = 6, VerticalSpacing = 6 };
    private readonly ComboBox _tagGroup = new() { PlaceholderText = "选择标签组", MinWidth = 180 };
    private readonly RadioButtons _copyright = new() { Header = "稿件类型", MaxColumns = 2 };
    private readonly TextBox _source = Field("转载来源");
    private readonly StackPanel _sourceRow = new() { Spacing = 4 };
    private readonly TextBlock _sourceHint = Muted();
    private readonly TextBox _cover = Field("封面图片");
    private readonly TextBox _dynamic = Field("动态文案（可选）");
    private readonly ToggleSwitch _openSubtitle = new() { Header = "允许观众投稿字幕", OnContent = "开", OffContent = "关" };
    private readonly StackPanel _subtitleRows = new() { Spacing = 8 };
    private readonly TextBox _sTitle = Field("原标题");
    private readonly TextBox _sUrl = Field("原视频链接");
    private readonly TextBox _sTranslated = Field("翻译后标题");
    private readonly TextBox _sUploader = Field("上传者");
    private readonly TextBox _sDesc = Field("原简介", multiline: true);
    private readonly TextBlock _validation = Body();
    private readonly StackPanel _validationPanel = new() { Spacing = 6, Visibility = Visibility.Collapsed };
    private readonly TextBlock _mediaNote = Muted();
    private readonly TextBlock _subtitleHint = Muted();
    private readonly Dictionary<string, TextBlock> _issueLabels = new();
    private List<string> _issueFields = new();
    private int _issueCursor;
    private int _errorCount;
    private int _warningCount;
    private Button _addSubtitleButton = null!;
    private readonly List<(string Code, TextBox Path, ComboBox Language)> _subtitleEditors = new();

    // account
    private readonly TextBlock _account = Body();
    private readonly TextBlock _accountNote = Muted();
    private readonly ComboBox _browser = new() { Header = "浏览器", MinWidth = 200 };
    private StatusBadge _accountBadge = null!;

    // templates
    private readonly TextBox _titleTemplate = Text("标题模板:");
    private readonly TextBox _descTemplate = Text("简介模板:", multiline: true);
    // 标签组: the groups are drafts in memory; the selector, the name, the tags and the default box edit the chosen one (like the Qt tag group card)
    private sealed class TagGroupDraft { public string Name = string.Empty; public string Tags = string.Empty; public bool Default; }
    private readonly List<TagGroupDraft> _groupDrafts = new();
    private readonly ComboBox _groupSelector = new() { MinWidth = 220 };
    private readonly TextBox _groupName = new() { PlaceholderText = "给这组标签起个名字" };
    private readonly TextBox _groupTags = new() { PlaceholderText = "使用逗号分隔标签", MinWidth = 260 };
    private readonly CheckBox _groupDefault = new() { Content = "设为默认组" };
    private readonly TextBlock _groupStatus = Muted();
    private int _groupIndex = -1;
    private bool _groupSync;
    private readonly ToggleCheckBox _autoTitle = new() { Content = "开启" };
    private const int MaxTagGroups = 50;
    private readonly TextBlock _categoriesNote = Muted();
    private readonly ToggleCheckBox _autoCategory = new() { Content = "开启" };
    private readonly ToggleCheckBox _autoTags = new() { Content = "开启" };
    private readonly ToggleCheckBox _compactPrompt = new() { Content = "开启" };
    private bool _recommendationLoading;
    private TextBox? _lastTemplateBox;
    private readonly TextBlock _previewTarget = Muted();
    private readonly TextBox _previewTitle = new() { IsReadOnly = true };
    private readonly TextBox _previewDescription = new() { IsReadOnly = true, AcceptsReturn = true, TextWrapping = TextWrapping.Wrap, MinHeight = 100, MaxHeight = 220 };
    private readonly TextBlock _previewError = Muted();
    private List<JsonElement> _previewGroups = new();
    private DispatcherQueueTimer _previewTimer = null!;
    private long _previewToken;
    private string _lastSessionNotice = string.Empty;
    private readonly SubmissionReloadEdge _edge = new();
    private string _optionsBaseline = string.Empty;
    private static readonly string[] FallbackBrowsers = { "edge", "chrome", "chromium", "brave", "opera", "opera_gx", "vivaldi", "firefox", "librewolf" };

    private List<ChoiceItem> _categoryChoices = new();
    private JsonElement _options;
    private JsonElement _current;
    private string? _currentId;
    private long _loadedRevision = -1;
    private bool _loading;
    private bool _dirty;
    private readonly SubmissionEditState _editState = new();
    private readonly SemaphoreSlim _editSave = new(1, 1);
    private bool _busy;
    private bool _hooked;
    private bool _optionsReady;
    private bool _categoriesApplied;

    public SubmissionPage()
    {
        InitializeComponent();
        NavigationCacheMode = Microsoft.UI.Xaml.Navigation.NavigationCacheMode.Required;
        _previewTimer = DispatcherQueue.CreateTimer();
        _previewTimer.Interval = TimeSpan.FromMilliseconds(400);
        _previewTimer.IsRepeating = false;
        _previewTimer.Tick += async (_, _) => await RefreshPreviewAsync();
        _autosaveTimer = DispatcherQueue.CreateTimer();
        _autosaveTimer.IsRepeating = false;
        _autosaveTimer.Tick += async (_, _) => await AutosaveAsync();
        BuildContent();
        PendingSaves.Register(FlushTemplatesAsync);
        KeyboardMap.Bind(this, "submission", "save-draft", KeyChords.Save, () => { if (WorkspaceVisible) _ = SaveDraftAsync(); });
        KeyboardMap.Bind(this, "submission", "submit", KeyChords.Submit, () => { if (WorkspaceVisible) _ = SubmitAsync(); });
        Loaded += async (_, _) => await OnLoadedAsync();
        Unloaded += (_, _) =>
        {
            _ = FlushTemplatesAsync();
            if (App.Bridge is null) return;
            App.Bridge.EventReceived -= OnHostEvent;
            App.Bridge.Disconnected -= OnDisconnected;
            _hooked = false;
        };
    }

    private bool WorkspaceVisible => _settingsRoute is null;

    /// <summary>The settings shell reuses this page so its dialogs, fields and host subscriptions keep one owner.</summary>
    public UIElement GetSettingsContent(string route)
    {
        ActivateSettings(route);
        return this;
    }

    public void ActivateSettings(string route)
    {
        if (!_settingsPanels.TryGetValue(route, out var panel)) throw new ArgumentException("未知投稿设置项。", nameof(route));
        _settingsRoute = route;
        _settingsContentHost.Content = null;
        _settingsContentHost.Content = panel;
        MoveNotice(_settingsRoot, 0);
        Content = _settingsRoot;
        if (route == "submission-template") SchedulePreview();
    }

    public void DeactivateSettings() => ShowWorkspace();

    public void ShowWorkspace()
    {
        _settingsRoute = null;
        _settingsContentHost.Content = null;
        _previewTimer.Stop();
        MoveNotice(_workspaceRoot, 1);
        Content = _workspaceRoot;
        ApplyLayout(_work.ActualWidth);
    }

    private void MoveNotice(Grid destination, int row)
    {
        Grid.SetRow(_notice, row);
        // InfoBar's projected Parent can be a template presenter. Keep the actual collection owner explicitly,
        // and make repeated navigation to the already-visible workspace a no-op.
        if (ReferenceEquals(_noticeOwner, destination) && destination.Children.IndexOf(_notice) >= 0) return;
        if (_noticeOwner is { } current && current.Children.IndexOf(_notice) >= 0) current.Children.Remove(_notice);
        if (destination.Children.IndexOf(_notice) < 0) destination.Children.Add(_notice);
        _noticeOwner = destination;
    }

    // ---- layout ----------------------------------------------------------------------------
    private void BuildContent()
    {
        var rowStyle = (Style)Application.Current.Resources["VrfPaneRowStyle"];
        _entryList.ItemsSource = _entries;
        _entryList.ItemTemplate = (DataTemplate)Resources["EntryTemplate"];
        _entryList.ItemContainerStyle = rowStyle;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_entryList, "稿件列表");
        _taskList.ItemsSource = _tasks;
        _taskList.ItemTemplate = (DataTemplate)Resources["TaskTemplate"];
        _taskList.ItemContainerStyle = rowStyle;
        _taskList.IsItemClickEnabled = false;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_taskList, "投稿队列");
        _draftList.ItemsSource = _drafts;
        _draftList.ItemTemplate = (DataTemplate)Resources["DraftTemplate"];
        _draftList.ItemContainerStyle = rowStyle;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_draftList, "草稿列表");
        _entryList.SelectionChanged += async (_, _) => { await OnEntrySelectedAsync(); if (_mode != SubmissionLayoutMode.Wide && _drawer == Drawer.Entries) SetDrawer(Drawer.None); };
        _copyright.Items.Add("自制"); _copyright.Items.Add("转载");
                _tagGroup.DisplayMemberPath = "Label";
        FillBrowsers(FallbackBrowsers);  // replaced by the host's own list (options.browsers) as soon as it is known
        foreach (var text in new[] { _title, _desc, _tags, _source, _cover, _dynamic, _sTitle, _sUrl, _sTranslated, _sUploader, _sDesc })
            text.TextChanged += (_, _) => { if (!_loading) { MarkDirty(); UpdateCounts(); } };
        _tags.TextChanged += (_, _) => RebuildChips();
        _copyright.SelectionChanged += (_, _) => { ApplyCopyrightState(); if (!_loading) MarkDirty(); };
        _openSubtitle.Toggled += (_, _) => { if (!_loading) MarkDirty(); };

        // the two destructive commands (each asks first, in its handler)
        _removeEntryButton = Danger("移除稿件", async (_, _) => await RemoveEntryAsync());
        _deleteDraftButton = Danger("删除草稿", async (_, _) => await DeleteDraftAsync());
        _workspaceViews.Items.Add(new SelectorBarItem { Text = "稿件" });
        _workspaceViews.Items.Add(new SelectorBarItem { Text = "投稿队列 · 0" });
        _workspaceViews.SelectedItem = _workspaceViews.Items[0];
        _workspaceViews.SelectionChanged += (_, _) => ShowWorkspaceView(ReferenceEquals(_workspaceViews.SelectedItem, _workspaceViews.Items[1]));
        var workspace = BuildWorkspace();
        _accountBadge = Badge(BadgeKind.Neutral, "未登录");
        _settingsPanels["submission-account"] = BuildAccountTab();
        _settingsPanels["submission-template"] = BuildTemplatesTab();
        _settingsPanels["submission-recommend"] = BuildRecommendationTab();
        _settingsRoot = new Grid { RowSpacing = 8 };
        _settingsRoot.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        _settingsRoot.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
        Grid.SetRow(_settingsContentHost, 1); _settingsRoot.Children.Add(_settingsContentHost);

        // Qt's submission page uses (24, 12, 24, 12) and 10 px between its blocks, not the shared (24, 16) page margin.
        var root = new Grid { Margin = new Thickness(24, 12, 24, 12), RowSpacing = 10 };
        root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        root.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
        root.Children.Add(Header("视频投稿", "添加本地视频，逐个检查后加入投稿队列；表单自动保存。",
            help: "逐个检查标题、简介、分区、标签、封面和字幕后加入投稿队列。稿件列表和表单修改会自动保存，下次启动时恢复；草稿与 Qt 前端共用；投稿结果未知时显示“待核对”，不会自动重复投稿。",
            selector: _workspaceViews));
        Grid.SetRow(_notice, 1); root.Children.Add(_notice); _noticeOwner = root;
        Grid.SetRow(workspace, 2); root.Children.Add(workspace);
        _workspaceRoot = root;
        Content = _workspaceRoot;
        SetEntryEnabled(false);
    }

    /// <summary>Wraps the content of a settings route like the other routes: from the left edge, up to the settings width, scrolling on its own.</summary>
    private static UIElement SettingsFrame(UIElement content)
    {
        var frame = new Grid { Padding = new Thickness(16, 4, 16, 16) };
        frame.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star), MaxWidth = (double)Application.Current.Resources["VrfSettingsMaxWidth"] });
        frame.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        frame.Children.Add(content);
        return new ScrollViewer { Content = frame, VerticalScrollBarVisibility = ScrollBarVisibility.Auto, HorizontalScrollBarVisibility = Microsoft.UI.Xaml.Controls.ScrollBarVisibility.Disabled, HorizontalScrollMode = ScrollMode.Disabled };
    }

    private static Border SettingsCard(params UIElement[] children)
    {
        var body = new StackPanel { Spacing = 12 };
        foreach (var child in children) body.Children.Add(child);
        return new Border { Style = (Style)Application.Current.Resources["VrfCardStyle"], Child = body };
    }

    /// <summary>B 站账号: the one card of Qt (账号状态; 从浏览器导入 / 导入 cookies.txt / 测试登录; 刷新投稿分区); its heading repeats the route title and is left out.</summary>
    private UIElement BuildAccountTab()
    {
        _browser.Header = null;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_browser, "浏览器");
        var status = new Controls.WrapPanel { HorizontalSpacing = 8, VerticalSpacing = 4 };
        status.Children.Add(new TextBlock { Text = "账号状态：", Style = (Style)Application.Current.Resources["VrfBodyTextStyle"], VerticalAlignment = VerticalAlignment.Center });
        status.Children.Add(_accountBadge);
        status.Children.Add(_account);
        var actions = Row(_browser, Btn("从浏览器导入", async (_, _) => await ImportBrowserAsync()),
            Btn("导入 cookies.txt", async (_, _) => await ImportCookieFileAsync()), Btn("测试登录", async (_, _) => await TestLoginAsync()));
        var categories = new Grid { ColumnSpacing = 12 };
        categories.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        categories.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        var refresh = Btn("刷新投稿分区", async (_, _) => await RefreshCategoriesAsync());
        _categoriesNote.VerticalAlignment = VerticalAlignment.Center;
        Grid.SetColumn(refresh, 1);
        categories.Children.Add(_categoriesNote);
        categories.Children.Add(refresh);
        var panel = new StackPanel { Spacing = 22 };
        panel.Children.Add(SettingsCard(status, _accountNote, actions, categories));
        return SettingsFrame(panel);
    }

    /// <summary>投稿推荐: the three cards of Qt plus the automatic title translation switch (bili_recommendations.auto_title, off by default; Qt has no such setting). Each kind of automatic suggestion has its own switch. The heading repeats the route title and is left out.</summary>
    private UIElement BuildRecommendationTab()
    {
        FrameworkElement RecommendCard(string title, string hint, ToggleCheckBox toggle, string icon)
        {
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(toggle, title);
            return SettingLayout.Row(title, hint, toggle, icon);
        }
        var cards = new List<FrameworkElement>
        {
            RecommendCard("自动翻译投稿标题", "稿件有标题后，自动请求一次标题翻译（默认关闭）", _autoTitle, "Edit"),
            RecommendCard("自动推荐投稿分区", "稿件有标题后，自动请求一次分区建议", _autoCategory, "Send"),
            RecommendCard("自动推荐投稿标签", "稿件有标题后，自动请求一次标签建议", _autoTags, "Tag"),
            RecommendCard("压缩推荐系统提示词", "小模型可关闭以使用完整约束", _compactPrompt, "Remove"),
        };
        foreach (var toggle in new[] { _autoTitle, _autoCategory, _autoTags, _compactPrompt })
        {
            toggle.Checked += async (_, _) => { if (!_recommendationLoading) await SaveRecommendationOptionsAsync(); };
            toggle.Unchecked += async (_, _) => { if (!_recommendationLoading) await SaveRecommendationOptionsAsync(); };
        }
        var section = SettingLayout.Section("投稿推荐", "", cards);
        section.Children.RemoveAt(0);
        return SettingsFrame(section);
    }

    /// <summary>A Qt form row with the label above its input (QFormLayout.WrapAllRows).</summary>
    private static StackPanel FormRow(string label, UIElement input)
    {
        var row = new StackPanel { Spacing = 4 };
        row.Children.Add(new TextBlock { Text = label, Style = (Style)Application.Current.Resources["VrfBodyTextStyle"] });
        row.Children.Add(input);
        return row;
    }

    private WrapPanel VariableButtons(Action<string> insert)
    {
        var flow = new WrapPanel { HorizontalSpacing = 8, VerticalSpacing = 6 };
        foreach (var name in new[] { "name", "handle", "title", "TRtitle", "url", "desc" })
        {
            var token = "${" + name + "}";
            flow.Children.Add(Btn(token, (_, _) => insert(token)));
        }
        return flow;
    }

    private static Grid InputWithAction(UIElement input, FrameworkElement action, VerticalAlignment alignment = VerticalAlignment.Stretch)
    {
        var row = new Grid { ColumnSpacing = 8 };
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        action.VerticalAlignment = alignment == VerticalAlignment.Stretch ? VerticalAlignment.Center : alignment;
        Grid.SetColumn(action, 1);
        row.Children.Add(input);
        row.Children.Add(action);
        return row;
    }

    /// <summary>投稿模板与标签组: 投稿模板, 标签组, 模板结果 (the three cards of Qt, in its order and with its labels).</summary>
    private UIElement BuildTemplatesTab()
    {
        foreach (var box in new[] { _titleTemplate, _descTemplate })
        {
            box.GotFocus += (_, _) => _lastTemplateBox = box;
            box.TextChanged += (_, _) => SchedulePreview();
        }
        _titleTemplate.Header = null;
        _descTemplate.Header = null;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_titleTemplate, "标题模板");
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_descTemplate, "简介模板");
        _descTemplate.MinHeight = 120;

        _groupName.TextChanged += (_, _) => OnGroupNameEdited();
        _groupTags.GotFocus += (_, _) => _lastTemplateBox = _groupTags;
        _groupTags.TextChanged += (_, _) => OnGroupTagsEdited();
        _groupDefault.Checked += (_, _) => OnGroupDefaultEdited();
        _groupDefault.Unchecked += (_, _) => OnGroupDefaultEdited();
        _groupSelector.SelectionChanged += (_, _) =>
        {
            if (_groupSync || _groupSelector.SelectedIndex < 0) return;
            _groupIndex = _groupSelector.SelectedIndex;
            ShowGroup();
        };
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_groupSelector, "标签组");
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_groupName, "组名称");
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_groupTags, "标签");

        var panel = new StackPanel { Spacing = 16 };
        panel.Children.Add(Card(Section("投稿模板"),
            Muted("插入变量:"), VariableButtons(InsertVariable),
            FormRow("标题模板:", _titleTemplate), FormRow("简介模板:", _descTemplate)));

        var groupControls = new StackPanel { Spacing = 8 };
        groupControls.Children.Add(_groupSelector);
        groupControls.Children.Add(Row(Btn("新建", (_, _) => CreateGroup()), Btn("复制", (_, _) => DuplicateGroup()), Btn("删除", async (_, _) => await DeleteGroupAsync())));
        panel.Children.Add(Card(Section("标签组"),
            FormRow("标签组:", groupControls), FormRow("组名称:", _groupName),
            FormRow("标签:", InputWithAction(_groupTags, Btn("复制", (_, _) => CopyText(_groupTags.Text, "标签")))),
            FormRow("默认选择:", _groupDefault), FormRow("插入变量:", VariableButtons(InsertVariable)), FormRow("标签状态:", _groupStatus)));

        _previewTarget.Text = "按视频投稿页当前稿件的来源资料预览。";
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_previewTitle, "标题预览");
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_previewDescription, "简介预览");
        var copyAll = Btn("复制全部模板结果", (_, _) => CopyText("标题预览:\n" + _previewTitleText + "\n\n简介预览:\n" + _previewDescriptionText, "全部模板结果"));
        copyAll.HorizontalAlignment = HorizontalAlignment.Right;
        _previewError.Visibility = Visibility.Collapsed;
        panel.Children.Add(Card(Section("模板结果"), _previewTarget,
            FormRow("标题预览:", InputWithAction(_previewTitle, Btn("复制", (_, _) => CopyText(_previewTitleText, "标题预览")))),
            FormRow("简介预览:", InputWithAction(_previewDescription, Btn("复制", (_, _) => CopyText(_previewDescriptionText, "简介预览")), VerticalAlignment.Top)),
            copyAll, _previewError));
        ShowGroup();
        return SettingsFrame(panel);
    }

    // ---- the tag group editor ---------------------------------------------------------------
    private static List<string> ParseTags(string text) =>
        text.Replace('，', ',').Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToList();

    private TagGroupDraft? CurrentGroup => _groupIndex >= 0 && _groupIndex < _groupDrafts.Count ? _groupDrafts[_groupIndex] : null;

    private static string UniqueGroupName(string name, IEnumerable<string> taken)
    {
        var used = taken.ToHashSet();
        var baseName = name.Trim().Length > 0 ? name.Trim() : "标签组";
        if (!used.Contains(baseName)) return baseName;
        for (var index = 2; ; index++)
            if (!used.Contains($"{baseName} {index}")) return $"{baseName} {index}";
    }

    /// <summary>Refills the selector from the drafts (without raising a selection) and shows the chosen group in the form.</summary>
    private void RefreshGroupSelector()
    {
        _groupSync = true;
        _groupSelector.Items.Clear();
        foreach (var group in _groupDrafts) _groupSelector.Items.Add(group.Name);
        if (_groupDrafts.Count > 0) _groupIndex = Math.Clamp(_groupIndex, 0, _groupDrafts.Count - 1); else _groupIndex = -1;
        _groupSelector.SelectedIndex = _groupIndex;
        _groupSync = false;
        ShowGroup();
    }

    private void ShowGroup()
    {
        var group = CurrentGroup;
        _groupSync = true;
        _groupName.Text = group?.Name ?? string.Empty;
        _groupTags.Text = group?.Tags ?? string.Empty;
        _groupDefault.IsChecked = group?.Default == true;
        _groupSync = false;
        var editable = group is not null;
        _groupName.IsEnabled = editable;
        _groupTags.IsEnabled = editable;
        _groupDefault.IsEnabled = editable;
        UpdateGroupStatus();
    }

    private void UpdateGroupStatus()
    {
        var group = CurrentGroup;
        if (group is null) { _groupStatus.Text = "尚未创建标签组。点「新建」开始。"; return; }
        var limits = _options.ValueKind == JsonValueKind.Object ? _options.Obj("limits") : default;
        var maxCount = limits.ValueKind == JsonValueKind.Object && limits.Int("tag_count") > 0 ? (int)limits.Int("tag_count") : 10;
        var maxLength = limits.ValueKind == JsonValueKind.Object && limits.Int("tag_length") > 0 ? (int)limits.Int("tag_length") : 20;
        var tags = ParseTags(group.Tags);
        var text = $"{tags.Count}/{maxCount} 个标签";
        if (tags.Count > maxCount) text += "，已超出 B 站的数量限制。";
        var overlong = tags.Where(tag => tag.Length > maxLength).ToList();
        if (overlong.Count > 0) text += $"；单个标签不能超过 {maxLength} 个字符：" + string.Join("、", overlong);
        if (_groupIndex < _previewGroups.Count)
        {
            var errors = _previewGroups[_groupIndex].Strings("errors");
            if (errors.Count > 0) text += "　（" + string.Join("；", errors) + "）";
        }
        _groupStatus.Text = text;
    }

    private void OnGroupNameEdited()
    {
        if (_groupSync || CurrentGroup is not { } group) return;
        group.Name = _groupName.Text;
        _groupSync = true;
        _groupSelector.Items[_groupIndex] = group.Name;
        _groupSelector.SelectedIndex = _groupIndex;
        _groupSync = false;
        SchedulePreview();
    }

    private void OnGroupTagsEdited()
    {
        if (_groupSync || CurrentGroup is not { } group) return;
        group.Tags = _groupTags.Text;
        UpdateGroupStatus();
        SchedulePreview();
    }

    private void OnGroupDefaultEdited()
    {
        if (_groupSync || CurrentGroup is not { } group) return;
        group.Default = _groupDefault.IsChecked == true;
        if (group.Default) foreach (var other in _groupDrafts) if (!ReferenceEquals(other, group)) other.Default = false;
        ScheduleTemplateSave();
    }

    private void CreateGroup()
    {
        if (_groupDrafts.Count >= MaxTagGroups) return;
        _groupDrafts.Add(new TagGroupDraft { Name = UniqueGroupName("标签组", _groupDrafts.Select(g => g.Name)) });
        _groupIndex = _groupDrafts.Count - 1;
        RefreshGroupSelector();
        SchedulePreview();
    }

    private void DuplicateGroup()
    {
        if (CurrentGroup is not { } group || _groupDrafts.Count >= MaxTagGroups) return;
        _groupDrafts.Add(new TagGroupDraft { Name = UniqueGroupName(group.Name, _groupDrafts.Select(g => g.Name)), Tags = group.Tags });
        _groupIndex = _groupDrafts.Count - 1;
        RefreshGroupSelector();
        SchedulePreview();
    }

    private async Task DeleteGroupAsync()
    {
        if (CurrentGroup is not { } group) return;
        if (!await ConfirmAsync(XamlRoot, "删除标签组", $"确定删除标签组「{group.Name}」吗？", "删除")) return;
        _groupDrafts.Remove(group);
        RefreshGroupSelector();
        SchedulePreview();
    }

    // ---- lifecycle -------------------------------------------------------------------------
    private async Task OnLoadedAsync()
    {
        if (App.Bridge is null || App.BridgeBootstrap is null) { Show(_notice, "没有连接到后台服务。请通过 main.py --frontend winui 启动本界面。", InfoBarSeverity.Error); return; }
        if (!_hooked)
        {
            App.Bridge.EventReceived += OnHostEvent;
            App.Bridge.Disconnected += OnDisconnected;
            _hooked = true;
        }
        await TryAsync(_notice, async () =>
        {
            await App.BridgeBootstrap;
            _options = (await App.Bridge.RequestAsync("submission.options", new { })).Clone();
            ApplyOptions(keepUnsavedEdits: true);
            ApplyState((await App.Bridge.RequestAsync("submission.state", new { })).Clone());
            SchedulePreview();
        }, "读取投稿状态失败");
    }

    private void OnDisconnected(string reason) => DispatcherQueue.TryEnqueue(() => Show(_notice, reason, InfoBarSeverity.Error));

    private void OnHostEvent(JsonElement message)
    {
        if (message.GetProperty("event").GetString() != "submission.changed") return;
        var payload = message.GetProperty("payload").Clone();
        DispatcherQueue.TryEnqueue(() => ApplyState(payload));
    }

    // ---- snapshots -------------------------------------------------------------------------
    /// <summary>
    /// Applies the host's option lists. <paramref name="keepUnsavedEdits"/> (used when the page is shown again) leaves the
    /// defaults, templates and tag-group editors alone while they hold edits that were not saved yet.
    /// </summary>
    private void ApplyOptions(bool keepUnsavedEdits = false)
    {
        ApplyCategoryOptions();
        var keep = keepUnsavedEdits && OptionsDirty;
        if (!keep)
        {
            var templates = _options.Obj("templates");
            _titleTemplate.Text = templates.Str("title");
            _descTemplate.Text = templates.Str("description");
            var groups = _options.Items("tag_groups");
            _groupDrafts.Clear();
            foreach (var group in groups) _groupDrafts.Add(new TagGroupDraft { Name = group.Str("name"), Tags = string.Join(", ", group.Strings("tags")), Default = group.Bool("default") });
            _groupIndex = 0;
            RefreshGroupSelector();
            _tagGroup.ItemsSource = groups.Select((g, i) => new ChoiceItem(i.ToString(), g.Str("name"))).ToList();
        }
        var recommendations = _options.Obj("recommendations");
        _recommendationLoading = true;
        _autoTitle.IsOn = recommendations.Bool("auto_title");
        _autoCategory.IsOn = recommendations.Bool("auto_category", true);
        _autoTags.IsOn = recommendations.Bool("auto_tags", true);
        _compactPrompt.IsOn = recommendations.Bool("compact_prompt", true);
        _recommendationLoading = false;
        _languages.Clear();
        foreach (var language in _options.Items("subtitle_languages")) _languages.Add((language.Str("code"), language.Str("label")));
        var browsers = _options.Strings("browsers");   // S8: the host owns the list of importable browsers
        FillBrowsers(browsers.Count > 0 ? browsers : FallbackBrowsers);
        _optionsReady = true;
        if (!keep) _optionsBaseline = OptionsSignature();
        UpdateCounts();
    }

    /// <summary>
    /// The category lists only. They are replaced when their content really changed, and what the user picked (in the
    /// entry form and in the defaults) stays selected: replacing ItemsSource blanks a ComboBox, which would otherwise
    /// raise a selection change that marks the form as edited.
    /// </summary>
    private void ApplyCategoryOptions()
    {
        var hostRows = _options.Items("categories");
        var categories = hostRows.Select(c => new ChoiceItem(c.Int("tid").ToString(), c.Str("label"))).ToList();
        var changed = !_categoriesApplied || categories.Count != _categoryChoices.Count
            || categories.Zip(_categoryChoices).Any(pair => pair.First.Value != pair.Second.Value || pair.First.Label != pair.Second.Label);
        if (changed)
        {
            var wasLoading = _loading;
            _loading = true;
            try
            {
                _categoryChoices = categories;
                _categoriesApplied = true;
                // The two-level view of the same list; a host that sends parent_name / child_name / parent_tid is used as it is, an older one is split from the label.
                _tree = CategoryTree.Build(hostRows.Select(c => CategoryTree.RowFrom((int)c.Int("tid"), c.Str("name"), c.Str("label"),
                    c.Str("parent_name"), c.Str("child_name"), (int)c.Int("parent_tid"))));
                SyncCategoryControls();
            }
            finally { _loading = wasLoading; }
        }
        _categoriesNote.Text = _options.Str("categories_note") + (_options.Bool("categories_live") ? string.Empty : "当前使用内置分区列表。");
    }

    private void FillBrowsers(IReadOnlyList<string> names)
    {
        if (_browser.Items.OfType<string>().SequenceEqual(names)) return;
        var keep = _browser.SelectedItem as string;
        _browser.Items.Clear();
        foreach (var name in names) _browser.Items.Add(name);
        _browser.SelectedItem = keep is not null && names.Contains(keep) ? keep : names.FirstOrDefault();
    }

    /// <summary>What the templates tab shows, so unsaved edits there can be told from the saved state.</summary>
    private string OptionsSignature() => string.Join("\u001f", new[]
    {
        _titleTemplate.Text, _descTemplate.Text,
        string.Join("\u001e", _groupDrafts.Select(g => $"{g.Name}\u001d{g.Tags}\u001d{g.Default}")),
    });

    private bool OptionsDirty => _optionsReady && OptionsSignature() != _optionsBaseline;

    private bool LoadBackSupported => App.Bridge?.Supports("submission.task_to_entry") == true;

    private void ApplyState(JsonElement state)
    {
        if (state.ValueKind != JsonValueKind.Object) return;
        // entries
        var selected = _editState.SelectionForRefresh(_currentId);
        var rows = state.Items("entries");
        // After a restart the entry that was open last time comes back (P01).
        if (selected is null && state.Str("active_entry_id") is { Length: > 0 } activeEntry && rows.Any(r => r.Str("entry_id") == activeEntry)) selected = activeEntry;
        _loading = true;
        ItemSync.Apply(_entries, rows, r => r.Str("entry_id"), e => e.Id, SubmissionEntryItem.From, (item, row) => item.Update(row));
        _entryList.SelectedItem = _entries.FirstOrDefault(e => e.Id == selected) ?? (selected is null ? _entries.FirstOrDefault() : null);
        _loading = false;
        if (_editState.AllowsBackgroundRefresh && _entryList.SelectedItem is null && _currentId is not null && !_dirty) { _currentId = null; _current = default; ClearForm(); }
        else if (_editState.AllowsBackgroundRefresh && _entryList.SelectedItem is SubmissionEntryItem item && item.Id != _currentId) _ = LoadEntryAsync(item.Id);
        else if (_editState.AllowsBackgroundRefresh && _currentId is not null && !_dirty && !_autosave.IsSaving)
        {
            var summary = rows.FirstOrDefault(r => r.Str("entry_id") == _currentId);
            if (summary.ValueKind == JsonValueKind.Object && summary.Int("revision") != _loadedRevision) _ = LoadEntryAsync(_currentId);
        }
        // tasks and drafts
        var loadBack = LoadBackSupported;
        var tasks = state.Items("tasks");
        ItemSync.Apply(_tasks, tasks, t => t.Str("task_id"), t => t.Id, t => HookTask(SubmissionTaskItem.From(t, loadBack)), (item, task) => item.Update(task, loadBack));
        var running = tasks.Count(t => t.Str("state") == "running");
        var queued = tasks.Count(t => t.Str("state") == "queued");
        var completed = tasks.Count(t => t.Str("state") == "completed");
        var check = tasks.Count(t => t.Bool("needs_check") && t.Str("state") == "failed");
        var failed = tasks.Count(t => t.Str("state") == "failed") - check;
        var cancelled = tasks.Count(t => t.Str("state") == "cancelled");
        _queueSummary.Text = SubmissionTaskText.QueueSummary(tasks.Count, running, queued, completed, check, failed, cancelled);
        _queueSummary.Visibility = tasks.Count == 0 ? Visibility.Collapsed : Visibility.Visible;
        _queueCheckNote.Visibility = check > 0 ? Visibility.Visible : Visibility.Collapsed;
        _emptyTasks.Visibility = tasks.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        _taskList.Visibility = tasks.Count == 0 ? Visibility.Collapsed : Visibility.Visible;
        _queueHead.Text = SubmissionTaskText.WithCount("投稿队列", tasks.Count);
        var selectedDraft = (_draftList.SelectedItem as SubmissionDraftItem)?.Id;
        var drafts = state.Items("drafts");
        ItemSync.Apply(_drafts, drafts, d => d.Str("draft_id"), d => d.Id, SubmissionDraftItem.From, (item, row) => item.Update(row));
        _draftList.SelectedItem = _drafts.FirstOrDefault(d => d.Id == selectedDraft);
        _draftHead.Text = SubmissionTaskText.WithCount("草稿", drafts.Count);
        _draftSection.Visibility = drafts.Count == 0 ? Visibility.Collapsed : Visibility.Visible;
        // S2: the host repeats this note in every snapshot; show it when it changes, not again after the user closed it.
        var draftsNotice = state.Str("drafts_notice");
        if (_edge.DraftsNoticeChanged(draftsNotice)) Show(_notice, draftsNotice, InfoBarSeverity.Warning);
        var sessionNotice = state.Str("session_notice");
        if (sessionNotice != _lastSessionNotice)
        {
            _lastSessionNotice = sessionNotice;
            if (sessionNotice.Length > 0) Show(_notice, sessionNotice, InfoBarSeverity.Warning);
        }
        // account
        ApplyAccount(state.Obj("account"));
        _categoriesNote.Text = state.Str("categories_note").Length > 0 ? state.Str("categories_note") : _categoriesNote.Text;
        // S1: the note "已加载 N 个…" stays the same for the rest of the session, so it is a level, not an event. Reload the
        // category lists once, when a refresh finishes.
        if (_edge.CategoriesRefreshFinished(state.Bool("categories_busy")) && _optionsReady) _ = ReloadOptionsAsync();
        UpdateWorkspaceCounts();
    }

    private async Task ReloadOptionsAsync()
    {
        try { _options = (await App.Bridge!.RequestAsync("submission.options", new { })).Clone(); ApplyCategoryOptions(); } catch (Exception) { /* keep the previous lists */ }
    }

    private void ApplyAccount(JsonElement account)
    {
        if (account.ValueKind != JsonValueKind.Object) return;
        var lines = new List<string>();
        if (!account.Bool("configured")) lines.Add("未登录：请从浏览器导入或导入 cookies.txt。");
        else
        {
            lines.Add("已保存登录凭据" + (account.Str("uid").Length > 0 ? $" · UID {account.Str("uid")}" : string.Empty)
                + (account.Str("source").Length > 0 ? $" · 来源 {account.Str("source")}" : string.Empty)
                + (account.Bool("expired") ? " · 已过期，请重新登录" : string.Empty));
            var verified = account.Obj("verified");
            if (verified.ValueKind == JsonValueKind.Object) lines.Add($"已核对：{verified.Str("nickname")} · 等级 {verified.Int("level")}");
        }
        _account.Text = string.Join("\n", lines);
        _accountNote.Text = account.Str("message");
        // the chip in the header: the account is visible from the form, not only after a submit failed on it
        if (!account.Bool("configured")) { _accountBadge.Kind = BadgeKind.Neutral; _accountBadge.Text = "未登录"; }
        else if (account.Bool("expired")) { _accountBadge.Kind = BadgeKind.NeedsCheck; _accountBadge.Text = "登录已过期"; }
        else { _accountBadge.Kind = BadgeKind.Completed; _accountBadge.Text = account.Str("uid").Length > 0 ? $"已登录 · UID {account.Str("uid")}" : "已登录"; }
    }

    // ---- entry commands --------------------------------------------------------------------
    private async Task<bool> Guard(Func<Task> operation, string failure = "操作未完成")
    {
        if (_busy) return false;
        _busy = true;
        try { return await TryAsync(_notice, operation, failure); }
        finally { _busy = false; }
    }

    private async Task AddVideosAsync()
    {
        IReadOnlyList<string> paths;
        try { paths = await HostUi.PickFilesAsync(".mp4", ".mkv", ".mov", ".avi", ".flv", ".webm", ".m4v", ".ts", ".wmv", ".mpg", ".mpeg"); }
        catch (Exception ex) { Show(_notice, $"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
        if (paths.Count == 0) return;
        await Guard(async () =>
        {
            var reply = await App.Bridge!.RequestAsync("submission.add_videos", new { paths }, mutation: true, timeout: TimeSpan.FromSeconds(30));
            var skipped = reply.Items("skipped");
            Notify("submission-add", $"已添加 {reply.Items("added").Count} 个视频" + (skipped.Count > 0 ? $"，{skipped.Count} 个未添加：{skipped[0].Str("message")}" : string.Empty),
                skipped.Count > 0 ? InfoBarSeverity.Warning : InfoBarSeverity.Success);
            var added = reply.Str("entry_id");
            ApplyState(reply.Obj("state"));
            if (added.Length > 0)
            {
                _entryList.SelectedItem = _entries.FirstOrDefault(e => e.Id == added);
                ShowWorkspaceView(false);
            }
        });
    }

    private async Task RemoveEntryAsync()
    {
        if (_currentId is null) return;
        if (!await ConfirmAsync(XamlRoot, "移除这个稿件？", "只会从列表移除，不会删除视频文件；未保存为草稿的修改将丢失。", "移除")) return;
        var id = _currentId;
        await Guard(async () =>
        {
            _currentId = null; _dirty = false;
            ApplyState((await App.Bridge!.RequestAsync("submission.remove", new { entry_id = id }, mutation: true)).Obj("state"));
        });
    }

    private async Task PickCoverAsync()
    {
        try { var file = await HostUi.PickFileAsync(".jpg", ".jpeg", ".png", ".webp", ".bmp"); if (file is not null) _cover.Text = file; }
        catch (Exception ex) { Show(_notice, $"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); }
    }

    private async Task AddSubtitleAsync()
    {
        try
        {
            var file = await HostUi.PickFileAsync(".srt");
            if (file is null) return;
            // S3: the first language no existing row uses (as Qt does), so a second track does not collide with the first.
            var guess = SubmissionReloadEdge.FirstUnusedLanguage(
                _languages.Select(l => l.Code), _subtitleEditors.Select(e => (e.Language.SelectedItem as ChoiceItem)?.Value));
            AddSubtitleRow(file, guess);
            MarkDirty();
        }
        catch (Exception ex) { Show(_notice, $"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); }
    }

    private async Task RefreshMediaAsync()
    {
        if (_currentId is null) return;
        await Guard(async () =>
        {
            await App.Bridge!.RequestAsync("submission.refresh_media", new { entry_id = _currentId }, mutation: true);
            Notify("submission-media", "正在查找同名封面与字幕，结果会自动出现。已有的选择不会被替换。", InfoBarSeverity.Informational);
        });
    }

    private async Task LoadDraftAsync()
    {
        if (_draftList.SelectedItem is not SubmissionDraftItem draft) { Show(_notice, "请先选择一个草稿。", InfoBarSeverity.Warning); return; }
        await Guard(async () =>
        {
            var reply = await App.Bridge!.RequestAsync("submission.load_draft", new { draft_id = draft.Id }, mutation: true);
            ApplyState(reply.Obj("state"));
            _entryList.SelectedItem = _entries.FirstOrDefault(e => e.Id == reply.Str("entry_id"));
            SetDrawer(Drawer.None);
            ShowWorkspaceView(false);
        });
    }

    private async Task DeleteDraftAsync()
    {
        if (_draftList.SelectedItem is not SubmissionDraftItem draft) return;
        if (!await ConfirmAsync(XamlRoot, "删除草稿？", "删除后无法恢复。", "删除")) return;
        await Guard(async () => ApplyState((await App.Bridge!.RequestAsync("submission.delete_draft", new { draft_id = draft.Id }, mutation: true)).Obj("state")));
    }

    // ---- account ---------------------------------------------------------------------------
    private async Task TestLoginAsync() => await Guard(async () =>
        ApplyState((await App.Bridge!.RequestAsync("submission.test_login", new { }, mutation: true)).Obj("state")));

    private async Task ImportBrowserAsync()
    {
        if (_browser.SelectedItem is not string browser) return;
        await Guard(async () =>
        {
            ApplyState((await App.Bridge!.RequestAsync("submission.import_browser", new { browser }, mutation: true, timeout: TimeSpan.FromSeconds(30))).Obj("state"));
            Show(_notice, "正在从浏览器导入，完成后状态会更新。部分浏览器需要关闭后重试或管理员权限。", InfoBarSeverity.Informational);
        });
    }

    private async Task ImportCookieFileAsync()
    {
        string? file;
        try { file = await HostUi.PickFileAsync(".txt", ".cookies", ".json"); }
        catch (Exception ex) { Show(_notice, $"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
        if (file is null) return;
        await Guard(async () =>
            ApplyState((await App.Bridge!.RequestAsync("submission.import_cookie_file", new { path = file }, mutation: true, timeout: TimeSpan.FromSeconds(30))).Obj("state")));
    }

    // ---- defaults & templates --------------------------------------------------------------
    private async Task RefreshCategoriesAsync() => await Guard(async () =>
    {
        await App.Bridge!.RequestAsync("submission.refresh_categories", new { }, mutation: true);
        Show(_notice, "正在刷新投稿分区（需要已登录），完成后列表会更新。", InfoBarSeverity.Informational);
    });

    private async Task SaveRecommendationOptionsAsync()
    {
        var changes = new Dictionary<string, object?>
        {
            ["auto_title"] = _autoTitle.IsOn, ["auto_category"] = _autoCategory.IsOn, ["auto_tags"] = _autoTags.IsOn, ["compact_prompt"] = _compactPrompt.IsOn,
        };
        await Guard(async () =>
        {
            _options = (await App.Bridge!.RequestAsync("submission.set_recommendation_options", new { changes }, mutation: true)).Clone();
            Show(_notice, "投稿推荐选项已保存。", InfoBarSeverity.Success);
        }, "保存投稿推荐选项失败");
        // Show what the host really saved, whether or not the request succeeded.
        _recommendationLoading = true;
        var saved = _options.Obj("recommendations");
        _autoTitle.IsOn = saved.Bool("auto_title");
        _autoCategory.IsOn = saved.Bool("auto_category", true);
        _autoTags.IsOn = saved.Bool("auto_tags", true);
        _compactPrompt.IsOn = saved.Bool("compact_prompt", true);
        _recommendationLoading = false;
    }

    // ---- P05: variable insertion and the template preview -----------------------------------------
    private string _previewTitleText = string.Empty, _previewDescriptionText = string.Empty;

    private void InsertVariable(string token)
    {
        var box = _lastTemplateBox ?? _titleTemplate;
        box.SelectedText = token;  // replaces the selection, or inserts at the caret
        box.Focus(FocusState.Programmatic);
    }

    private void SchedulePreview()
    {
        if (!_optionsReady) return;
        _previewTimer.Stop();
        _previewTimer.Start();
        ScheduleTemplateSave();
    }

    private async Task RefreshPreviewAsync()
    {
        if (App.Bridge is null || !_optionsReady) return;
        var token = ++_previewToken;
        var entryId = _currentId;
        var groups = _groupDrafts.Select(g => new { name = g.Name.Trim(), tags = ParseTags(g.Tags) }).ToList();
        try
        {
            var payload = HostUi.Args(("entry_id", entryId), ("title", _titleTemplate.Text), ("description", _descTemplate.Text.Replace("\r", "\n")), ("tag_groups", groups));
            var preview = (await App.Bridge.RequestAsync("submission.preview_templates", payload)).Clone();
            if (token != _previewToken) return;  // a newer preview is on its way
            _previewTarget.Text = preview.Bool("uses_entry") ? $"按视频投稿页当前稿件的来源资料预览：{_current.Str("video_name")}" : "按视频投稿页当前稿件的来源资料预览。（未选稿件时用示例数据）";
            _previewTitleText = preview.Str("title");
            _previewDescriptionText = preview.Str("description");
            _previewTitle.Text = _previewTitleText;
            _previewDescription.Text = _previewDescriptionText;
            var problems = new List<string>();
            if (preview.Str("title_error").Length > 0) problems.Add(preview.Str("title_error"));
            if (preview.Str("description_error").Length > 0) problems.Add(preview.Str("description_error"));
            _previewError.Text = string.Join("\n", problems);
            _previewError.Visibility = problems.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
            _previewGroups = preview.Items("groups").Select(g => g.Clone()).ToList();
            UpdateGroupStatus();
        }
        catch (Exception ex)
        {
            if (token == _previewToken) _previewTarget.Text = $"预览暂时不可用：{HostUi.Describe(ex)}";
        }
    }

    // ---- templates and tag groups are written as they are edited (Qt has no save button there either) ---------------------------------------
    private Microsoft.UI.Dispatching.DispatcherQueueTimer? _templateSaveTimer;
    private Task? _templateSaving;

    private void ScheduleTemplateSave()
    {
        if (!OptionsDirty) return;
        _templateSaveTimer ??= DispatcherQueue.CreateTimer();
        _templateSaveTimer.Stop();
        _templateSaveTimer.IsRepeating = false;
        _templateSaveTimer.Interval = TimeSpan.FromMilliseconds(700);
        _templateSaveTimer.Tick -= OnTemplateSaveTick;
        _templateSaveTimer.Tick += OnTemplateSaveTick;
        _templateSaveTimer.Start();
    }

    private async void OnTemplateSaveTick(Microsoft.UI.Dispatching.DispatcherQueueTimer sender, object args)
    {
        sender.Stop();
        await FlushTemplatesAsync();
    }

    /// <summary>Writes the templates and the tag groups when they differ from what the host has (also when the window closes).</summary>
    public async Task FlushTemplatesAsync()
    {
        _templateSaveTimer?.Stop();
        while (_templateSaving is { IsCompleted: false } running) await running;
        var task = WriteTemplatesAsync();
        _templateSaving = task;
        await task;
    }

    private async Task WriteTemplatesAsync()
    {
        if (!OptionsDirty || App.Bridge?.IsConnected != true) return;
        // What is sent is what the baseline becomes; the editors keep what they show (the user may be typing in them).
        var signature = OptionsSignature();
        var title = _titleTemplate.Text;
        var description = _descTemplate.Text.Replace("\r", "\n");
        var groups = _groupDrafts.Select(g => new { name = g.Name.Trim(), tags = ParseTags(g.Tags), @default = g.Default }).ToList();
        try
        {
            _options = (await App.Bridge.RequestAsync("submission.set_templates", new { title, description, tag_groups = groups }, mutation: true)).Clone();
            _optionsBaseline = signature;
            _tagGroup.ItemsSource = _options.Items("tag_groups").Select((g, i) => new ChoiceItem(i.ToString(), g.Str("name"))).ToList();
            App.MainWindow?.Notifier.Dismiss("submission-templates");
            if (OptionsDirty) ScheduleTemplateSave();
        }
        catch (Exception ex)
        {
            Notify("submission-templates", $"模板与标签组未能保存：{HostUi.Describe(ex)} 修改仍保留在页面上，下一次修改时会重试。", InfoBarSeverity.Warning);
        }
    }
}
