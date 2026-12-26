using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using static VideoRepublishForge.Frontend.Infrastructure.PageKit;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Terms (Settings > 术语与专名, hosted by <see cref="ProductSettingsPage"/>; there is no navigation entry of its own): three groups like the Qt page - 术语预设,
/// 字段替换, 专有名词表 - each with its import / manage buttons, rule count and prompt parameters in place. The whole-table editors are a management view
/// ("管理…", with a way back) of this same page, so a draft is the same object whether it is shown or not. The host edits the product's
/// own tables in the <c>subforge.terms</c> format. Each table is edited as one draft (E01): rows are changed in
/// place (E02, including the whole-column enable switch), importing only fills the draft, and "确定" saves the whole
/// table in one host transaction while "取消" throws the draft away. Saving rules that contain common words asks
/// for a one-use decision with a per-row choice (E03). A table that failed to load completely is read-only.
/// The draft logic is <see cref="TermDraftTable"/>, the table is <see cref="TermTableView"/>; this page does the host calls. Unsaved drafts
/// are marked on the group, on the settings entry and on the navigation item, and the page follows the translation (editing is locked while one runs).
/// The prompt settings (use the tables, mode, similarity, minimum match) have no save button, as in Qt: a change is written a moment later through the complete
/// settings transaction. Only the table drafts (the management view, "确定" / "取消" like Qt's dialog) can be unsaved.
/// </summary>
public sealed partial class TermsPage : Page
{
    private const double MinimumTableHeight = 420;

    private readonly InfoBar _notice = PageKit.Notice();
    private readonly ComboBox _presets = new() { MinWidth = 240, DisplayMemberPath = "Label" };
    private readonly TextBlock _summary = Muted();
    private readonly List<TermTable> _tables = new();
    private readonly TabSwitcher _switcher;
    private readonly PromptSettings _prompt;
    private readonly ScrollViewer _scroll = new() { VerticalScrollBarVisibility = ScrollBarVisibility.Auto, HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled, HorizontalScrollMode = ScrollMode.Disabled };
    private readonly StackPanel _head = new() { Spacing = 22 };
    private readonly TextBlock _glossaryCount = Muted("规则: 0");
    private readonly TextBlock _nounCount = Muted("专有名词: 0");
    private long _glossaryRules;
    private long _properNouns;
    private readonly Button _renameButton;
    private readonly Button _deleteButton;
    private readonly Grid _tableHost;
    private readonly Microsoft.UI.Dispatching.DispatcherQueueTimer _settleTimer;
    private bool _suppress;
    private bool _busy;
    private bool _refreshing;
    private JsonElement _current;

    public TermsPage()
    {
        InitializeComponent();
        NavigationCacheMode = Microsoft.UI.Xaml.Navigation.NavigationCacheMode.Required;
        var glossary = new TermTable(this, "glossary", "字段替换", "把常见的错误或变体拼写规范成指定写法；规则按顺序执行，可以级联，上移/下移会改变执行顺序。");
        var nouns = new TermTable(this, "proper_nouns", "专有名词", "为翻译提供参考的人名、地名；译名可留空，表示只标记为专名。");
        _tables.Add(glossary); _tables.Add(nouns);
        var (tabBar, tabHost, switcher) = TabSwitcher.Build(("字段替换表", glossary.View), ("专有名词表", nouns.View));
        _switcher = switcher;
        _tableHost = tabHost;
        _prompt = new PromptSettings(this);
        PendingSaves.Register(FlushAsync);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_presets, "当前预设");
        _glossaryCount.VerticalAlignment = VerticalAlignment.Center;
        _nounCount.VerticalAlignment = VerticalAlignment.Center;
        _summary.Visibility = Visibility.Collapsed;
        _summary.Margin = new Thickness(0, 6, 0, 0);
        // Qt: the default preset can be neither renamed nor deleted (both buttons are disabled while it is the current one).
        _renameButton = Btn("重命名", async (_, _) => await PresetAsync("rename"));
        _deleteButton = Btn("删除", async (_, _) => await PresetAsync("delete"));
        var presetEditor = Row(_presets, Btn("新建", async (_, _) => await PresetAsync("create")), Btn("复制", async (_, _) => await PresetAsync("copy")),
            _renameButton, _deleteButton);
        _head.Children.Add(SettingLayout.Section("术语预设", "", new FrameworkElement[]
        {
            SettingLayout.Row("当前预设", "含替换表与专名表；切换只影响后续翻译", presetEditor, "Document"),
            _summary,
        }));
        _head.Children.Add(SettingLayout.Section("字段替换", "", new[]
        {
            SettingLayout.Row("替换规则", "", Row(Btn("导入...", async (_, _) => await ImportToDraftAsync(0)), Btn("管理...", async (_, _) => await ManageTableAsync(0)), _glossaryCount), "Dictionary"),
        }.Concat(_prompt.Glossary)));
        _head.Children.Add(SettingLayout.Section("专有名词表", "", new[]
        {
            SettingLayout.Row("名词条目", "为翻译提供参考，并加入拼写检查已知名称", Row(Btn("导入...", async (_, _) => await ImportToDraftAsync(1)), Btn("管理...", async (_, _) => await ManageTableAsync(1)), _nounCount), "Contact"),
        }.Concat(_prompt.Nouns)));
        _head.Children.Add(_notice);
        // As wide as the settings content (a Stretch panel with a MaxWidth would be centred) and with the same inner margins as the other settings routes; the page
        // brings no title of its own (the settings page shows the route name) and is the only scroller while it is embedded.
        var frame = new Grid { Padding = new Thickness(16, 4, 16, 16) };
        frame.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star), MaxWidth = (double)Application.Current.Resources["VrfSettingsMaxWidth"] });
        frame.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        frame.Children.Add(_head);
        _scroll.Content = frame;
        Content = _scroll;
        _presets.SelectionChanged += async (_, _) => await OnPresetSelectedAsync();
        _settleTimer = DispatcherQueue.CreateTimer();
        _settleTimer.Interval = TimeSpan.FromMilliseconds(1200);
        _settleTimer.IsRepeating = false;
        _settleTimer.Tick += async (_, _) => await RefreshStateAsync();
        Loaded += async (_, _) =>
        {
            if (App.Bridge is not null)
            {
                App.Bridge.EventReceived -= OnHostEvent;
                App.Bridge.EventReceived += OnHostEvent;
            }
            await RefreshAsync();
        };
        Unloaded += (_, _) =>
        {
            _ = FlushAsync();
            if (App.Bridge is not null) App.Bridge.EventReceived -= OnHostEvent;
            _settleTimer.Stop();
        };
        UpdateDraftMarkers();
    }

    /// <summary>The whole-table editor of one table, in place of the settings groups; "返回术语设置" brings the groups back (the draft stays where it is).</summary>
    private Task ManageTableAsync(int index)
    {
        var view = _tables[index].View;
        _tableHost.Children.Remove(view);
        var manager = new Grid { RowSpacing = 8, Padding = new Thickness(16, 4, 16, 8) };
        _head.Children.Remove(_notice);
        manager.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        manager.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
        manager.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        Grid.SetRow(_notice, 2);
        manager.Children.Add(_notice);
        var back = Btn("返回术语设置", (_, _) =>
        {
            manager.Children.Remove(view);
            manager.Children.Remove(_notice);
            _head.Children.Add(_notice);
            _tableHost.Children.Add(view);
            Content = _scroll;
        });
        var title = new TextBlock { Text = index == 0 ? "管理字段替换表" : "管理专有名词表", Style = (Style)Application.Current.Resources["VrfSubsectionTitleStyle"], VerticalAlignment = VerticalAlignment.Center };
        manager.Children.Add(Row(back, title));
        Grid.SetRow(view, 1);
        view.Visibility = Visibility.Visible;
        manager.Children.Add(view);
        Content = manager;
        return Task.CompletedTask;
    }

    /// <summary>"导入…" on a group: the file only fills the draft, so the management view opens right away to review it and to save with "确定".</summary>
    private async Task ImportToDraftAsync(int index)
    {
        await _tables[index].ImportAsync();
        if (_tables[index].Dirty) await ManageTableAsync(index);
    }

    // ---- state -----------------------------------------------------------------------------------
    private async Task RefreshAsync()
    {
        if (App.Bridge is null || App.BridgeBootstrap is null) { Show(_notice, "没有连接到后台服务。请通过 main.py --frontend winui 启动本界面。", InfoBarSeverity.Error); return; }
        await TryAsync(async () =>
        {
            await App.BridgeBootstrap;
            ApplyState((await App.Bridge.RequestAsync("terms.state", new { })).Clone());
            foreach (var table in _tables) await table.ReloadAsync();
            await _prompt.LoadAsync();
            if (_tables.Any(t => t.Dirty)) Show(_notice, "有尚未保存的草稿：点“确定”保存或“取消”丢弃。", InfoBarSeverity.Warning);
        }, "读取术语失败");
    }

    private void ApplyState(JsonElement state)
    {
        _suppress = true;
        var items = state.Items("presets").Select(p => new ChoiceItem(p.Str("id"), p.Str("name"))).ToList();
        _presets.ItemsSource = items;
        _presets.SelectedItem = items.FirstOrDefault(i => i.Value == state.Str("current_id"));
        _suppress = false;
        var counts = state.Obj("counts");
        _glossaryRules = counts.Int("glossary");
        _properNouns = counts.Int("proper_nouns");
        var busy = state.Bool("translation_busy");
        _summary.Text = busy ? "翻译进行中，暂时不能修改术语（编辑按钮已禁用，翻译结束后可继续）。" : string.Empty;
        _summary.Visibility = busy ? Visibility.Visible : Visibility.Collapsed;
        RefreshCounts();
        _renameButton.IsEnabled = !state.Bool("is_default");
        _deleteButton.IsEnabled = !state.Bool("is_default");
        var readOnly = state.Obj("read_only");
        foreach (var table in _tables) table.SetReadOnly(readOnly.Bool(table.Name), state.Bool("translation_busy"));
        if (state.Str("notice").Length > 0) Show(_notice, state.Str("notice"), InfoBarSeverity.Warning);
        _current = state;
    }

    /// <summary>
    /// Re-reads only the page state (presets, counts, read-only flags and whether a translation is running). It does not touch the drafts, so
    /// it is safe whenever the translation starts or ends while this page is open.
    /// </summary>
    private async Task RefreshStateAsync()
    {
        if (_refreshing || App.Bridge?.IsConnected != true) return;
        _refreshing = true;
        try { ApplyState((await App.Bridge.RequestAsync("terms.state", new { })).Clone()); }
        catch (Exception) { /* the next event or the next visit reads it again */ }
        finally { _refreshing = false; }
    }

    /// <summary>
    /// A translation started or ended (tasks.changed): the host refuses table edits while one runs, so the editing buttons follow it at
    /// once instead of at the next visit. The host's busy flag can lag the final event a little, hence the second read.
    /// </summary>
    private void OnHostEvent(JsonElement message)
    {
        if (message.GetProperty("event").GetString() != "tasks.changed") return;
        var terminal = message.TryGetProperty("payload", out var payload) && payload.ValueKind == JsonValueKind.Object && payload.Bool("terminal");
        DispatcherQueue.TryEnqueue(async () =>
        {
            await RefreshStateAsync();
            if (terminal) { _settleTimer.Stop(); _settleTimer.Start(); }
        });
    }

    /// <summary>
    /// True while either table holds edits that were not saved with "确定". The page is cached while another page is shown, so the main window asks about this
    /// before closing (a draft is otherwise lost without any prompt). The prompt settings are not a draft: they are written as they are changed.
    /// </summary>
    public bool HasUnsavedDraft => _tables.Any(table => table.Dirty);

    /// <summary>Writes a prompt setting that is still waiting (leaving the page, closing the window).</summary>
    public Task FlushAsync() => _prompt.FlushAsync();

    /// <summary>The dot on the tab headers and on the navigation item: a draft is waiting for "确定".</summary>
    internal void UpdateDraftMarkers()
    {
        for (var i = 0; i < _tables.Count; i++)
        {
            var table = _tables[i];
            var title = table.Name == "glossary" ? "字段替换表" : "专有名词表";
            _switcher.SetHeader(i, table.Dirty ? $"{title} ●" : title);
            if (i < _switcher.Bar.Items.Count)
                Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_switcher.Bar.Items[i], table.Dirty ? $"{title}，有未保存的修改" : title);
        }
        RefreshCounts();
        App.MainWindow?.SetTermsDraftBadge(HasUnsavedDraft);
    }

    /// <summary>The count beside each group's buttons, with a word for an unsaved draft (the table itself is only open in the management view).</summary>
    private void RefreshCounts()
    {
        _glossaryCount.Text = $"规则: {_glossaryRules}" + (_tables[0].Dirty ? " · 有未保存的草稿" : string.Empty);
        _nounCount.Text = $"专有名词: {_properNouns}" + (_tables[1].Dirty ? " · 有未保存的草稿" : string.Empty);
        // Qt: the two "enable" boxes can only be used once the table has an entry ("添加规则后可启用"); the saved choice itself is not changed.
        _prompt?.SetRuleCounts(_glossaryRules, _properNouns);
    }

    /// <summary>Asks before a draft is thrown away by an action that replaces the tables (preset switch, create, delete).</summary>
    private async Task<bool> ConfirmDiscardAsync(string action)
    {
        if (!_tables.Any(t => t.Dirty)) return true;
        return await ConfirmAsync(XamlRoot, "丢弃未保存的草稿？", $"字段替换表或专有名词表里有尚未保存的修改；{action}会丢弃它们。", "丢弃并继续");
    }

    private async Task OnPresetSelectedAsync()
    {
        if (_suppress || _presets.SelectedItem is not ChoiceItem item || item.Value == _current.Str("current_id")) return;
        if (!await ConfirmDiscardAsync("切换预设"))
        {
            _suppress = true; _presets.SelectedItem = (_presets.ItemsSource as IEnumerable<ChoiceItem>)?.FirstOrDefault(i => i.Value == _current.Str("current_id")); _suppress = false;
            return;
        }
        await Guard(async () =>
        {
            ApplyState((await App.Bridge!.RequestAsync("terms.preset_activate", new { preset_id = item.Value }, mutation: true)).Clone());
            foreach (var table in _tables) await table.ReloadAsync(reset: true);
            Say($"已切换到“{item.Label}”。", InfoBarSeverity.Success);
        }, "预设切换失败");
        _suppress = true; _presets.SelectedItem = (_presets.ItemsSource as IEnumerable<ChoiceItem>)?.FirstOrDefault(i => i.Value == _current.Str("current_id")); _suppress = false;
    }

    private async Task<string?> AskNameAsync(string title, string initial)
    {
        var box = new TextBox { Text = initial, MaxLength = 80, Header = "预设名称" };
        var dialog = HostUi.CreateDialog(XamlRoot, title, box, primary: "确定", close: "取消", defaultButton: ContentDialogButton.Primary);
        return await dialog.ShowAsync() == ContentDialogResult.Primary && box.Text.Trim().Length > 0 ? box.Text.Trim() : null;
    }

    private async Task PresetAsync(string action)
    {
        var currentId = _current.Str("current_id");
        var currentName = (_presets.SelectedItem as ChoiceItem)?.Label ?? string.Empty;
        if (action is "rename" or "delete" && _current.Bool("is_default")) { Say("默认预设不能重命名或删除。", InfoBarSeverity.Warning); return; }
        if (action == "delete" && !await ConfirmAsync(XamlRoot, "删除术语预设？", $"确定删除“{currentName}”吗？此操作无法撤销。", "删除")) return;
        if (action != "rename" && !await ConfirmDiscardAsync(action == "copy" ? "复制预设（副本基于已保存的内容，并会切换到副本）" : action == "delete" ? "删除预设" : "新建预设")) return;
        var name = action switch
        {
            "create" => await AskNameAsync("新建术语预设", string.Empty),
            "copy" => await AskNameAsync("复制术语预设", currentName + " 副本"),
            "rename" => await AskNameAsync("重命名术语预设", currentName),
            _ => string.Empty,
        };
        if (name is null) return;
        await Guard(async () =>
        {
            JsonElement? result = action switch
            {
                "create" => await App.Bridge!.RequestAsync("terms.preset_create", new { name }, mutation: true),
                "rename" => await App.Bridge!.RequestAsync("terms.preset_rename", new { preset_id = currentId, name }, mutation: true),
                "delete" => await App.Bridge!.RequestAsync("terms.preset_delete", new { preset_id = currentId }, mutation: true),
                _ => await HostUi.RequestWithRowChoicesAsync(XamlRoot, "terms.preset_copy", (d, rows) => HostUi.Args(("name", name), ("disabled_rows", rows), ("decision_id", d)), mutation: true),
            };
            if (result is null || result.Value.Str("status") == "cancelled") { Say("已取消。", InfoBarSeverity.Informational); return; }
            ApplyState(result.Value.Clone());
            foreach (var table in _tables) await table.ReloadAsync(reset: true);
            Say("完成。", InfoBarSeverity.Success);
        }, "预设操作失败");
    }

    // ---- plumbing --------------------------------------------------------------------------------
    /// <summary>A short result in the shell's notice stack (it does not push the page down); persistent notes use the page's own bar.</summary>
    internal static void Say(string message, InfoBarSeverity severity) => Notify("terms.result", message, severity);

    private async Task<bool> TryAsync(Func<Task> operation, string failure)
    {
        try { await operation(); return true; }
        catch (Exception ex)
        {
            Say($"{failure}：{HostUi.Describe(ex)}", InfoBarSeverity.Error);
            return false;
        }
    }

    internal async Task<bool> Guard(Func<Task> operation, string failure = "操作未完成")
    {
        if (_busy) return false;
        _busy = true;
        try { return await TryAsync(operation, failure); }
        finally { _busy = false; }
    }

    internal void UpdateState(JsonElement state) => ApplyState(state.Clone());

    // ---- prompt settings ---------------------------------------------------------------------------
    /// <summary>
    /// "提示词设置": whether the tables are used and how a rule is admitted to the prompt. These live here, next to the rules they are about
    /// (the settings page only points here). As in Qt there is no save button: a change is written through the complete settings transaction
    /// right away (a typed number a moment after the last key); only the values the user changed are sent, the host merges them into the complete settings and
    /// writes all of it, so nothing else in the settings is touched. Similarity is shown as a percentage, the minimum match length is 0-50.
    /// </summary>
    private sealed class PromptSettings
    {
        private readonly TermsPage _page;
        private readonly List<SettingField> _fields = new();
        private bool _loaded;
        private bool _loading;
        private bool _saving;
        private ToggleField _useGlossary = null!;
        private ToggleField _useNouns = null!;
        private Microsoft.UI.Dispatching.DispatcherQueueTimer? _timer;
        private Task? _writing;

        public PromptSettings(TermsPage page)
        {
            _page = page;
            _useGlossary = new ToggleField("use_glossary", "启用字段替换", "添加规则后可启用", "启用字段替换") { Icon = "CheckMark" };
            Add(Glossary, _useGlossary);
            Add(Glossary, new RadioChoiceField("glossary_mode", "规则应用方式", new[]
            {
                ("prompt_only", "仅提示词"), ("replace_only", "仅处理替换"), ("pre_prompt_post", "替换并提供翻译参考"),
            }) { Icon = "BulletedList" });
            Add(Glossary, new ToggleField("glossary_prompt_force_all", "强制全部放入提示词", "增加请求长度；不按相似度和字数筛选", "开启") { Icon = "Send" });
            Add(Glossary, new PercentField("glossary_prompt_similarity", "提示词匹配相似度", "只提供达到此相似度的规则", "%") { Icon = "Search" });
            Add(Glossary, new IntField("glossary_prompt_min_matching_chars", "最小匹配字数", 0, 50, "仅限制模糊匹配；完整词语精确命中不受限") { Icon = "Filter" });
            _useNouns = new ToggleField("use_proper_nouns", "启用专有名词表", "仅供提示词参考，不直接替换；添加条目后可用", "启用专有名词表 (仅提示词)") { Icon = "CheckMark" };
            Add(Nouns, _useNouns);
            Add(Nouns, new ToggleField("proper_noun_prompt_force_all", "强制全部放入提示词", "增加请求长度；不按相似度和字数筛选", "开启") { Icon = "Send" });
            Add(Nouns, new PercentField("proper_noun_prompt_similarity", "提示词匹配相似度", "只提供达到此相似度的专有名词", "%") { Icon = "Search" });
            Add(Nouns, new IntField("proper_noun_prompt_min_matching_chars", "最小匹配字数", 0, 50, "仅限制模糊匹配；完整词语精确命中不受限") { Icon = "Filter" });
        }

        /// <summary>The setting rows of each group (the page puts them under the group's import / manage row).</summary>
        public List<FrameworkElement> Glossary { get; } = new();
        public List<FrameworkElement> Nouns { get; } = new();

        /// <summary>Without any rule (or any proper noun) the matching "enable" box is disabled, as in Qt.</summary>
        public void SetRuleCounts(long glossary, long nouns)
        {
            _useGlossary.SetEnabled(glossary > 0);
            _useNouns.SetEnabled(nouns > 0);
        }

        private void Add(List<FrameworkElement> rows, SettingField field)
        {
            _fields.Add(field);
            rows.Add(SettingLayout.Row(field));
            field.Edited += () => { if (_loaded && !_loading) Schedule(field.Typed ? 800 : 150); };
        }

        private void Schedule(int delayMs)
        {
            _timer ??= _page.DispatcherQueue.CreateTimer();
            _timer.Stop();
            _timer.IsRepeating = false;
            _timer.Interval = TimeSpan.FromMilliseconds(delayMs);
            _timer.Tick -= OnTick;
            _timer.Tick += OnTick;
            _timer.Start();
        }

        private async void OnTick(Microsoft.UI.Dispatching.DispatcherQueueTimer sender, object args)
        {
            sender.Stop();
            await FlushAsync();
        }

        /// <summary>Reads the saved values; a change that is still waiting to be written is kept (the page is shown again and again, and a visit must not eat it).</summary>
        public async Task LoadAsync()
        {
            if (_saving || _fields.Any(field => field.Changed && _loaded)) return;
            var settings = await HostSettings.GetAsync();
            _loading = true;
            try { foreach (var field in _fields) field.Load(settings); }
            finally { _loading = false; }
            _loaded = true;
        }

        public async Task FlushAsync()
        {
            _timer?.Stop();
            while (_writing is { IsCompleted: false } running) await running;
            var task = WriteAsync();
            _writing = task;
            await task;
        }

        private async Task WriteAsync()
        {
            if (!_loaded) return;
            var changes = new Dictionary<string, object?>();
            foreach (var field in _fields)
                if (field.TryCollect(out var value)) changes[field.Key] = value;
            if (changes.Count == 0) return;
            _saving = true;
            try
            {
                var view = await HostSettings.UpdateAsync(changes);
                var again = false;
                _loading = true;
                try { foreach (var field in _fields) again |= AutoWrite.After(field, changes, view); }
                finally { _loading = false; }
                if (again) Schedule(150);
            }
            catch (Exception ex)
            {
                Say($"提示词设置未能保存：{HostUi.Describe(ex)} 修改仍保留在页面上，下一次修改时会重试。", InfoBarSeverity.Error);
            }
            finally { _saving = false; }
        }
    }

    // ---- one table: the host calls around a draft ---------------------------------------------------
    /// <summary>One table (replacement rules or proper nouns): the draft, its view, and the commands that load, save, import and export it.</summary>
    private sealed class TermTable
    {
        private const int StageChunk = 1000;
        private readonly TermsPage _page;
        private bool _loadFailed;
        private bool _translationBusy;

        public TermTable(TermsPage page, string name, string title, string help)
        {
            _page = page;
            Name = name;
            Draft = new TermDraftTable(name, ordered: name == "glossary", warnEmptyTarget: name == "glossary");
            View = new TermTableView(Draft, title + "条目：" + help);
            Draft.Changed += page.UpdateDraftMarkers;
            View.Message += (message, severity) => Say(message, severity);
            View.CommitRequested += CommitAsync;
            View.DiscardRequested += DiscardAsync;
            View.ImportRequested += ImportAsync;
            View.ExportRequested += ExportAsync;
            View.ReplaceFileRequested += ReplaceUnreadableAsync;
        }

        public string Name { get; }
        public TermDraftTable Draft { get; }
        public TermTableView View { get; }
        public bool Dirty => Draft.Dirty;

        public void SetReadOnly(bool loadFailed, bool translationBusy)
        {
            _loadFailed = loadFailed; _translationBusy = translationBusy;
            View.SetState(loadFailed, translationBusy, App.Bridge?.IsConnected == true);
        }

        private bool Locked => _loadFailed || _translationBusy;

        // ---- loading ------------------------------------------------------------------------
        public async Task ReloadAsync(bool reset = false)
        {
            if (App.Bridge is null) return;
            if (Draft.Dirty && !reset) { View.Refresh(); return; }  // an unsaved draft is never replaced silently
            var rows = new List<(string Source, string Target, bool Enable)>();
            var digest = string.Empty;
            var loadFailed = false;
            for (var offset = 0; ;)
            {
                var result = (await App.Bridge.RequestAsync("terms.list", new { table = Name, offset, limit = 500, query = string.Empty })).Clone();
                if (offset == 0) { digest = result.Str("digest"); loadFailed = result.Bool("read_only"); }
                var page = result.Items("rows");
                foreach (var row in page) rows.Add((row.Str("source"), row.Str("target"), row.Bool("enable")));
                offset += page.Count;
                if (page.Count == 0 || offset >= result.Int("matched")) break;
            }
            _loadFailed = loadFailed;
            if (reset) View.ResetSearch();
            Draft.Load(rows, digest);
            View.SetState(_loadFailed, _translationBusy, App.Bridge?.IsConnected == true);
            View.MarkLoaded();
        }

        // ---- commit / discard ---------------------------------------------------------------
        private async Task CommitAsync()
        {
            if (!Draft.Dirty || Locked) return;
            var empty = Draft.FirstEmptySource();
            if (empty >= 0)
            {
                View.Reveal(Draft.All[empty]);
                Say($"第 {empty + 1} 行的原文为空：请填写或删除该行后再保存。", InfoBarSeverity.Warning);
                return;
            }
            var rows = Draft.Payload().Select(r => new { source = r.Source, target = r.Target, enable = r.Enable }).ToList();
            var count = rows.Count;
            var digest = Draft.BaseDigest;
            await _page.Guard(async () =>
            {
                var staging = Guid.NewGuid().ToString("N");
                var offset = 0;
                do
                {
                    await App.Bridge!.RequestAsync("terms.stage_rows",
                        new { table = Name, staging_id = staging, offset, rows = rows.Skip(offset).Take(StageChunk).ToList() },
                        mutation: true, timeout: TimeSpan.FromSeconds(30));
                    offset += StageChunk;
                } while (offset < count);
                var result = await HostUi.RequestWithRowChoicesAsync(_page.XamlRoot, "terms.replace_table",
                    (d, closed) => HostUi.Args(("table", Name), ("staging_id", staging), ("count", count), ("expected_digest", digest),
                        ("disabled_rows", closed), ("decision_id", d)), mutation: true, timeout: TimeSpan.FromSeconds(60));
                if (result is null || result.Value.Str("status") == "cancelled")
                {
                    Say("已取消，没有保存；草稿仍保留，可以继续修改。", InfoBarSeverity.Informational);
                    return;
                }
                _page.UpdateState(result.Value);
                await ReloadAsync(reset: true);
                Say($"已保存 {result.Value.Int("saved")} 条。", InfoBarSeverity.Success);
            }, "保存失败，草稿已保留");
        }

        private async Task DiscardAsync()
        {
            if (!Draft.Dirty) return;
            if (!await ConfirmAsync(_page.XamlRoot, "丢弃草稿？", "本表自上次保存以来的全部修改（包括导入的内容）都会被丢弃。", "丢弃草稿")) return;
            await _page.Guard(async () =>
            {
                await ReloadAsync(reset: true);
                Say("已丢弃草稿，恢复为已保存的内容。", InfoBarSeverity.Informational);
            }, "恢复失败");
        }

        // ---- import / export ----------------------------------------------------------------
        public async Task ImportAsync()
        {
            if (Locked) return;
            string? file;
            try { file = await HostUi.PickFileAsync(".json"); }
            catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
            if (file is null) return;
            var dialog = HostUi.CreateDialog(_page.XamlRoot, "导入到草稿",
                "替换会用文件内容取代当前草稿；追加会保留当前条目，只加入原文不重复的条目。导入只修改草稿：点“确定”才保存，点“取消”可整个丢弃。支持单表 JSON 与 subforge.terms 文档。",
                primary: "替换草稿", secondary: "追加（跳过重复）", close: "取消");
            var choice = await dialog.ShowAsync();
            if (choice == ContentDialogResult.None) return;
            var replace = choice == ContentDialogResult.Primary;
            await _page.Guard(async () =>
            {
                var preview = (await App.Bridge!.RequestAsync("terms.import_preview", new { table = Name, path = file }, mutation: true, timeout: TimeSpan.FromSeconds(60))).Clone();
                var incoming = new List<(string Source, string Target, bool Enable)>();
                void Take(JsonElement page) { foreach (var row in page.Items("rows")) incoming.Add((row.Str("source"), row.Str("target"), row.Bool("enable"))); }
                Take(preview);
                var total = (int)preview.Int("total");
                while (incoming.Count < total)
                {
                    var more = (await App.Bridge!.RequestAsync("terms.import_rows", new { table = Name, import_id = preview.Str("import_id"), offset = incoming.Count, limit = 500 })).Clone();
                    var before = incoming.Count;
                    Take(more);
                    if (incoming.Count == before) break;
                }
                View.ResetSearch();
                if (replace) { Draft.ImportReplace(incoming); Say($"已导入 {incoming.Count} 条到草稿。点“确定”才会保存，点“取消”可丢弃。", InfoBarSeverity.Success); }
                else
                {
                    var (added, skipped) = Draft.ImportAppend(incoming);
                    Say($"已导入 {added} 条到草稿" + (skipped > 0 ? $"，跳过重复 {skipped} 条" : string.Empty) + "。点“确定”才会保存，点“取消”可丢弃。", InfoBarSeverity.Success);
                }
            }, "导入失败");
        }

        /// <summary>A table that could not be loaded completely stays read-only until a complete file replaces it.</summary>
        private async Task ReplaceUnreadableAsync()
        {
            string? file;
            try { file = await HostUi.PickFileAsync(".json"); }
            catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
            if (file is null) return;
            if (!await ConfirmAsync(_page.XamlRoot, "用文件替换整个词表？", "当前词表没有完整加载，无法解析的记录会被文件内容取代；其余内容也会被替换。建议先确认文件是完整的备份。", "替换并恢复写入")) return;
            await _page.Guard(async () =>
            {
                var result = await HostUi.RequestWithRowChoicesAsync(_page.XamlRoot, "terms.import_file",
                    (d, closed) => HostUi.Args(("table", Name), ("path", file), ("mode", "replace"), ("disabled_rows", closed), ("decision_id", d)),
                    mutation: true, timeout: TimeSpan.FromSeconds(60));
                if (result is null || result.Value.Str("status") == "cancelled") { Say("已取消，没有保存。", InfoBarSeverity.Informational); return; }
                _page.UpdateState(result.Value);
                _loadFailed = false;
                await ReloadAsync(reset: true);
                Say($"已导入 {result.Value.Int("imported")} 条，词表恢复可写。", InfoBarSeverity.Success);
            }, "替换失败");
        }

        private async Task ExportAsync(string format)
        {
            if (Draft.Dirty) { Say("有未保存的草稿：先点“确定”保存或“取消”丢弃，再导出。", InfoBarSeverity.Warning); return; }
            string? path;
            try { path = await HostUi.PickSaveJsonAsync(format == "document" ? "terms" : Name); }
            catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
            if (path is null) return;
            await _page.Guard(async () =>
            {
                var result = await HostUi.RequestWithRowChoicesAsync(_page.XamlRoot, "terms.export_file",
                    (d, closed) => HostUi.Args(("table", Name), ("path", path), ("format", format), ("disabled_rows", closed), ("decision_id", d)),
                    mutation: true, timeout: TimeSpan.FromSeconds(60));
                if (result is null || result.Value.Str("status") == "cancelled") Say("已取消导出。", InfoBarSeverity.Informational);
                else Say($"已导出到 {path}", InfoBarSeverity.Success);
            }, "导出失败");
        }
    }
}
