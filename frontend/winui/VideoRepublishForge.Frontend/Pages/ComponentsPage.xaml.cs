using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using static VideoRepublishForge.Frontend.Infrastructure.PageKit;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Component management (Settings > 工具与组件, hosted by <see cref="ProductSettingsPage"/>; there is no navigation entry of its own). The local inventory
/// only looks at file lists and sizes (never payload hashes); an install downloads, verifies size and SHA-256 and installs atomically. If the official source
/// fails, the bundled fallback source is used only after a fresh confirmation for that one operation - never remembered. Layout as in Qt: ONE "组件更新" card
/// (automatic check switch and "检查全部" together; the check period is shown in its text, not edited), the default-FFmpeg card, then flat groups without
/// folding - 外部工具, Whisper 资源 (with the Whisper model selector in the same card), Qwen 转写, 文本对齐, 语音模型运行时, 拼写词典. Each component is a compact row
/// (<see cref="ComponentRow"/>: icon, name, status badge, ONE main button and a "..." menu). Groups with many near-identical entries (Whisper models,
/// spell-check dictionaries) show a searchable selector and ONE row for the chosen entry; only the chosen entry is checked locally. "Check all" is the host's
/// aggregate; switching a selector never touches it. The page has no title and no scroll of its own beyond the one it needs: it is the settings route's content.
/// </summary>
public sealed partial class ComponentsPage : Page
{
    private readonly ToggleSwitch _autoCheck = new() { OnContent = "已开启", OffContent = "已关闭" };
    private readonly TextBlock _ffmpegStatus = Muted();
    private readonly StackPanel _groups = new() { Spacing = 16 };
    private readonly SettingRow _updatesRow;
    private readonly Button _checkAll;
    private readonly Button _clearFfmpeg;
    private readonly Dictionary<string, JsonElement> _views = new();
    private readonly Dictionary<string, ComponentRow> _rows = new();
    private readonly Dictionary<string, GroupSection> _sections = new();
    private readonly HashSet<string> _resolveRequested = new();
    private OpenCodeRow? _opencode;
    private bool _loadingUpdates;
    private bool _hooked;
    private bool _loaded;

    public ComponentsPage()
    {
        InitializeComponent();
        NavigationCacheMode = Microsoft.UI.Xaml.Navigation.NavigationCacheMode.Required;
        _checkAll = Btn("检查全部", async (_, _) => await CheckAllAsync(), icon: "Sync");
        _clearFfmpeg = Btn("恢复默认", async (_, _) => await SetFfmpegAsync(null));
        _autoCheck.Toggled += async (_, _) => { if (!_loadingUpdates) await SaveAutoCheckAsync(enabled: _autoCheck.IsOn); };
        AutomationProperties.SetName(_autoCheck, "自动检查更新");

        // One card holds the switch and "检查全部"; the line under its title (automatic check state, period, last result) is the card's description.
        _updatesRow = PageKit.SettingRow("组件更新", Row(_autoCheck, _checkAll), "自动检查：已开启 · 每 24 小时，仅检查，不自动安装");
        _updatesRow.IconName = "Refresh";
        var updates = Card(_updatesRow);
        var ffmpegRow = PageKit.SettingRow("默认 FFmpeg", Row(Btn("选择 FFmpeg", async (_, _) => await ChooseFfmpegAsync()), _clearFfmpeg),
            "供新任务使用；恢复默认使用已安装组件");
        ffmpegRow.IconName = "Video";
        var ffmpeg = Card(ffmpegRow);
        var content = new StackPanel { Spacing = 16, HorizontalAlignment = HorizontalAlignment.Stretch };
        content.Children.Add(updates);
        content.Children.Add(ffmpeg);
        content.Children.Add(_groups);
        // The settings route brings the title and the outer margin; this scroller is the only one on the route (the settings page's own is hidden for it).
        Content = new ScrollViewer
        {
            Content = ContentFrame(content),
            VerticalScrollBarVisibility = ScrollBarVisibility.Auto, HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled,
            HorizontalScrollMode = ScrollMode.Disabled,
        };

        Loaded += async (_, _) => await OnLoadedAsync();
        Unloaded += (_, _) =>
        {
            if (App.Bridge is null) return;
            App.Bridge.EventReceived -= OnHostEvent;
            App.Bridge.Disconnected -= OnDisconnected;
            _hooked = false;
        };
    }

    /// <summary>As wide as the area up to the settings width, from the left edge (a Stretch panel with a MaxWidth would be centred).</summary>
    private static Grid ContentFrame(UIElement content)
    {
        var frame = new Grid { Padding = new Thickness(16, 4, 16, 16) };
        frame.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star), MaxWidth = (double)Application.Current.Resources["VrfSettingsMaxWidth"] });
        frame.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        frame.Children.Add(content);
        return frame;
    }

    private async Task OnLoadedAsync()
    {
        if (App.Bridge is null || App.BridgeBootstrap is null) { Say("没有连接到后台服务。请通过 main.py --frontend winui 启动本界面。", InfoBarSeverity.Error); return; }
        if (!_hooked)
        {
            App.Bridge.EventReceived += OnHostEvent;
            App.Bridge.Disconnected += OnDisconnected;
            _hooked = true;
        }
        await RunAsync(async () =>
        {
            await App.BridgeBootstrap;
            var state = (await App.Bridge.RequestAsync("components.state", new { })).Clone();
            if (!_loaded) { Build(state); _loaded = true; }
            else foreach (var group in state.Items("groups")) foreach (var item in group.Items("items")) Update(item);
            ApplyUpdates(state.Obj("updates"));
            _opencode?.Apply(state.Obj("opencode"), announce: false);
            await ResolveOpenGroupsAsync();
        }, "读取组件状态失败");
    }

    private void OnDisconnected(string reason) => DispatcherQueue.TryEnqueue(() =>
    {
        Say(reason, InfoBarSeverity.Error);
        foreach (var id in _views.Keys.ToList()) Update(_views[id]);   // every row greys out its buttons
        ApplyUpdatesButtons();
    });

    private void OnHostEvent(JsonElement message)
    {
        var name = message.GetProperty("event").GetString();
        if (name is not ("components.changed" or "components.notice")) return;
        var payload = message.GetProperty("payload").Clone();
        DispatcherQueue.TryEnqueue(() =>
        {
            if (name == "components.notice")
            {
                Say(payload.Str("message"), payload.Str("level") == "info" ? InfoBarSeverity.Informational : InfoBarSeverity.Warning);
                return;
            }
            foreach (var item in payload.Items("items")) Update(item);
            if (payload.Obj("updates").ValueKind == JsonValueKind.Object) ApplyUpdates(payload.Obj("updates"));
            if (payload.Obj("opencode").ValueKind == JsonValueKind.Object) _opencode?.Apply(payload.Obj("opencode"), announce: true);
        });
    }

    /// <summary>A result for the user in the shell's notice stack (one line per kind, replaced by the next one).</summary>
    private static void Say(string message, InfoBarSeverity severity) =>
        Notify(severity == InfoBarSeverity.Error ? "components.error" : "components.result", message, severity);

    private async Task<bool> RunAsync(Func<Task> operation, string failure)
    {
        try { await operation(); return true; }
        catch (Exception ex)
        {
            Say($"{failure}：{HostUi.Describe(ex)}", InfoBarSeverity.Error);
            return false;
        }
    }

    // ---- groups ------------------------------------------------------------------------------------------------------------------------

    /// <summary>One flat section: a heading and the card with its rows (built when the page is first filled). No folding.</summary>
    private sealed class GroupSection
    {
        public string Key = string.Empty;
        public string Title = string.Empty;
        public bool Selector;
        public string Unavailable = string.Empty;
        public List<string> Ids = new();
        public Border Card = null!;
        /// <summary>When set, the section's rows go into the card of that section (no heading of its own): the Whisper model selector sits in the Whisper 资源 card.</summary>
        public string? MergeInto;
        public bool Expanded;
        public bool Built;
        public string Selected = string.Empty;
        public ComponentRow? SelectorRow;
        public AutoSuggestBox? Picker;
    }

    private void Build(JsonElement state)
    {
        _groups.Children.Clear();
        _sections.Clear();
        foreach (var group in state.Items("groups"))
        {
            foreach (var item in group.Items("items")) _views[item.Str("component_id")] = item.Clone();
            foreach (var section in SectionsOf(group))
            {
                _sections[section.Key] = section;
                if (section.MergeInto is { } host && _sections.TryGetValue(host, out var hostSection)) section.Card = hostSection.Card;
                else _groups.Children.Add(BuildSection(section));
                SetExpanded(section, true, animate: false);
            }
        }
    }

    /// <summary>
    /// The host's groups as the Qt page shows them: the Whisper model selector joins the Whisper 资源 card, the Qwen speech models split into 转写 and 对齐 (the host
    /// view does not carry the purpose, so the aligner is told by its id), the dictionaries are titled Hunspell.
    /// </summary>
    private static IEnumerable<GroupSection> SectionsOf(JsonElement group)
    {
        var key = group.Str("key");
        var ids = group.Items("items").Select(i => i.Str("component_id")).ToList();
        var selector = group.Bool("selector");
        var unavailable = group.Str("unavailable");
        switch (key)
        {
            case "whisper_models":
                yield return new GroupSection { Key = key, Title = "Whisper 模型", Selector = selector, Unavailable = unavailable, Ids = ids, MergeInto = "whisper" };
                break;
            case "speech_models" when ids.Count > 0:
                foreach (var alignment in new[] { false, true })
                {
                    var part = ids.Where(id => id.Contains("aligner", StringComparison.OrdinalIgnoreCase) == alignment).ToList();
                    if (part.Count > 0)
                        yield return new GroupSection { Key = alignment ? "speech_alignment" : "speech_transcription", Title = alignment ? "文本对齐" : "Qwen 转写", Ids = part };
                }
                break;
            case "speech_models":
                yield return new GroupSection { Key = key, Title = "语音模型", Unavailable = unavailable, Ids = ids };
                break;
            default:
                yield return new GroupSection
                {
                    Key = key, Title = key == "hunspell" ? "Hunspell" : group.Str("title"), Selector = selector, Unavailable = unavailable, Ids = ids,
                };
                break;
        }
    }

    private FrameworkElement BuildSection(GroupSection section)
    {
        var title = new TextBlock { Text = section.Title, Style = (Style)Application.Current.Resources["VrfSectionTitleStyle"], VerticalAlignment = VerticalAlignment.Center };
        AutomationProperties.SetHeadingLevel(title, Microsoft.UI.Xaml.Automation.Peers.AutomationHeadingLevel.Level2);
        // Like the Qt page, every component (and every selector) is a card of its own inside the group; this holder has no surface.
        section.Card = new Border { Visibility = Visibility.Collapsed, Child = new StackPanel { Spacing = 4 } };
        var holder = new StackPanel { Spacing = 8 };
        holder.Children.Add(title);
        holder.Children.Add(section.Card);
        return holder;
    }

    private void SetExpanded(GroupSection section, bool expanded, bool animate)
    {
        section.Expanded = expanded;
        if (expanded && !section.Built) BuildBody(section);
        AnimatedVisibility.SetShown(section.Card, expanded, animate);
        AutomationProperties.SetItemStatus(section.Card, expanded ? "已展开" : "已收起");
        if (expanded && _loaded) _ = ResolveSectionAsync(section);
    }

    private void BuildBody(GroupSection section)
    {
        section.Built = true;
        var panel = (StackPanel)section.Card.Child;
        if (section.Ids.Count == 0)
        {
            panel.Children.Add(CardOf(new TextBlock
            {
                Text = section.Unavailable.Length > 0 ? section.Unavailable : "没有可用的条目。", Style = (Style)Application.Current.Resources["VrfWarningTextStyle"],
                TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 12, 0, 12), IsTextSelectionEnabled = true,
            }));
            return;
        }
        if (section.Selector)
        {
            BuildSelector(section, panel);
            return;
        }
        for (var i = 0; i < section.Ids.Count; i++)
        {
            var row = NewRow();
            _rows[section.Ids[i]] = row;
            panel.Children.Add(CardOf(row));
            if (_views.TryGetValue(section.Ids[i], out var view)) row.Apply(view, Connected);
        }
        if (section.Key == "tools")
        {
            _opencode = new OpenCodeRow(this);
            panel.Children.Add(CardOf(_opencode.Root));
        }
    }

    private static Border CardOf(UIElement content) =>
        new() { Style = (Style)Application.Current.Resources["VrfCardStyle"], Padding = new Thickness(16, 4, 16, 4), Child = content };

    private ComponentRow NewRow()
    {
        var row = new ComponentRow();
        row.ActionRequested += OnRowAction;
        row.VersionsRequested += OnVersionsRequested;
        row.VersionChosen += OnVersionChosen;
        return row;
    }

    // ---- selector groups (Whisper models, dictionaries) ----------------------------------------------------------------------------------

    private void BuildSelector(GroupSection section, StackPanel panel)
    {
        var picker = new AutoSuggestBox
        {
            PlaceholderText = $"搜索{section.Title}（名称或编号）…", QueryIcon = IconBinding.Glyph("Search", 14), TextMemberPath = nameof(SelectorChoice.Name),
            DisplayMemberPath = nameof(SelectorChoice.Text), MinWidth = 240, HorizontalAlignment = HorizontalAlignment.Stretch,
        };
        AutomationProperties.SetName(picker, $"选择{section.Title}");
        var title = section.Key == "whisper_models" ? "Whisper 模型" : "Hunspell 词典";
        var hintText = section.Key == "whisper_models" ? "先选模型，再检查、下载或安装" : "先选语言，再检查、下载或安装";
        var head = new SettingRow { Title = title, Description = hintText, IconName = section.Key == "whisper_models" ? "Microphone" : "Dictionary", Field = picker, ForceStacked = true };
        panel.Children.Add(CardOf(head));
        section.Picker = picker;
        section.SelectorRow = NewRow();
        panel.Children.Add(CardOf(section.SelectorRow));

        picker.GotFocus += (_, _) => { if (string.IsNullOrWhiteSpace(picker.Text) || picker.Text == NameOf(section.Selected)) FillChoices(section, string.Empty, open: true); };
        picker.TextChanged += (_, e) =>
        {
            if (e.Reason == AutoSuggestionBoxTextChangeReason.UserInput) FillChoices(section, picker.Text, open: false);
        };
        picker.SuggestionChosen += (_, e) => { if (e.SelectedItem is SelectorChoice choice) Select(section, choice.Id); };
        picker.QuerySubmitted += (_, e) =>
        {
            if (e.ChosenSuggestion is SelectorChoice chosen) { Select(section, chosen.Id); return; }
            var matches = ComponentRows.Filter(FactsOf(section), e.QueryText);
            if (matches.Count >= 1) Select(section, matches[0].Id);
        };
        Select(section, section.Selected.Length > 0 ? section.Selected : section.Ids[0]);
    }

    private sealed record SelectorChoice(string Id, string Name, string Text);

    private IEnumerable<ComponentFacts> FactsOf(GroupSection section) =>
        section.Ids.Where(_views.ContainsKey).Select(id => ComponentFacts.From(_views[id]));

    private string NameOf(string id) => _views.TryGetValue(id, out var view) ? view.Str("name") : id;

    private void FillChoices(GroupSection section, string query, bool open)
    {
        if (section.Picker is not { } picker) return;
        var choices = ComponentRows.Filter(FactsOf(section), query)
            .Select(facts => new SelectorChoice(facts.Id, facts.Name, $"{facts.Name}  ·  {ComponentRows.BadgeText(facts, ComponentRows.SeverityOf(facts))}")).ToList();
        picker.ItemsSource = choices;
        if (open) picker.IsSuggestionListOpen = choices.Count > 0;
    }

    /// <summary>Shows another entry in the one row and checks it locally (once). Nothing about "check all" is touched.</summary>
    private void Select(GroupSection section, string id)
    {
        section.Selected = id;
        if (section.Picker is { } picker)
        {
            if (picker.Text != NameOf(id)) picker.Text = NameOf(id);
            picker.IsSuggestionListOpen = false;
        }
        if (_views.TryGetValue(id, out var view)) section.SelectorRow?.Apply(view, Connected);
        if (_loaded) _ = ResolveIdsAsync(new[] { id });
    }

    // ---- resolving (local file list and sizes only) -----------------------------------------------------------------------------------

    private async Task ResolveOpenGroupsAsync()
    {
        foreach (var section in _sections.Values.Where(s => s.Expanded)) await ResolveSectionAsync(section);
    }

    private Task ResolveSectionAsync(GroupSection section) =>
        ResolveIdsAsync(section.Selector ? (section.Selected.Length > 0 ? new[] { section.Selected } : Array.Empty<string>()) : section.Ids);

    private async Task ResolveIdsAsync(IEnumerable<string> ids)
    {
        var todo = ids.Where(i => _resolveRequested.Add(i)).ToList();
        if (todo.Count == 0) return;
        await RunAsync(async () => { await App.Bridge!.RequestAsync("components.resolve", new { component_ids = todo }, mutation: true); }, "本地检查失败");
    }

    private void Update(JsonElement item)
    {
        var id = item.Str("component_id");
        if (id.Length == 0) return;
        var view = item.Clone();
        _views[id] = view;
        if (_rows.TryGetValue(id, out var row)) row.Apply(view, Connected);
        foreach (var section in _sections.Values)
        {
            if (!section.Selector || section.Selected != id) continue;
            section.SelectorRow?.Apply(view, Connected);
            // The name is only known once the entry was looked at: the box shows it then (unless the user is typing in it).
            if (section.Picker is { } picker && !picker.IsFocusEngaged && picker.Text != NameOf(id) && picker.FocusState == FocusState.Unfocused) picker.Text = NameOf(id);
        }
    }

    private void Apply(JsonElement reply)
    {
        var component = reply.Obj("component");
        if (component.ValueKind == JsonValueKind.Object) Update(component);
    }

    // ---- check all / automatic check / default FFmpeg ---------------------------------------------------------------------------------------

    private static string Stamp(double seconds) =>
        seconds <= 0 ? "从未" : DateTimeOffset.FromUnixTimeSeconds((long)seconds).ToLocalTime().ToString("yyyy-MM-dd HH:mm");

    private bool _checking;

    private void ApplyUpdates(JsonElement updates)
    {
        if (updates.ValueKind != JsonValueKind.Object) return;
        _loadingUpdates = true;
        var available = updates.Bool("available", true);
        _autoCheck.IsOn = updates.Bool("auto_check_enabled", true);
        _autoCheck.IsEnabled = available;
        _loadingUpdates = false;
        _checking = updates.Bool("checking");
        var result = _checking ? "正在检查全部组件…" : updates.Str("summary").Length > 0 ? updates.Str("summary") : $"最近成功：{Stamp(updates.Num("last_success_at"))}";
        _updatesRow.Description = $"自动检查：{(_autoCheck.IsOn ? "已开启" : "已关闭")} · 每 {updates.Int("interval_hours", 24)} 小时，仅检查，不自动安装 · {result}";
        var path = updates.Obj("overrides").Str("ffmpeg");
        _ffmpegStatus.Text = path.Length > 0 ? $"当前全局默认：{path}" : "当前使用已安装的 FFmpeg 组件（未设置全局默认）。";
        _clearFfmpeg.Tag = path.Length > 0 && available;
        ApplyUpdatesButtons();
    }

    private void ApplyUpdatesButtons()
    {
        _checkAll.IsEnabled = !_checking && Connected;
        _clearFfmpeg.IsEnabled = _clearFfmpeg.Tag is true && Connected;
    }

    private async Task CheckAllAsync()
    {
        _checkAll.IsEnabled = false;
        var ok = await RunAsync(async () =>
        {
            ApplyUpdates((await App.Bridge!.RequestAsync("components.check_all", new { }, mutation: true)).Obj("updates"));
            Say("正在逐个向官方来源检查，结果会汇总显示；不会安装任何内容。", InfoBarSeverity.Informational);
        }, "无法开始检查全部");
        if (!ok) ApplyUpdatesButtons();
    }

    private async Task SaveAutoCheckAsync(bool enabled)
    {
        await RunAsync(async () =>
        {
            ApplyUpdates((await App.Bridge!.RequestAsync("components.set_auto_check", HostUi.Args(("enabled", enabled)), mutation: true)).Obj("updates"));
        }, "保存自动检查设置失败");
        // Show what the host really saved.
        try { ApplyUpdates((await App.Bridge!.RequestAsync("components.state", new { })).Obj("updates")); } catch (Exception) { /* keep the shown values */ }
    }

    private async Task ChooseFfmpegAsync()
    {
        string? file;
        try { file = await HostUi.PickFileAsync(".exe"); }
        catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
        if (file is not null) await SetFfmpegAsync(file);
    }

    private async Task SetFfmpegAsync(string? path) => await RunAsync(async () =>
    {
        var reply = await App.Bridge!.RequestAsync("components.set_override", HostUi.Args(("component_id", "ffmpeg"), ("path", path)), mutation: true);
        ApplyUpdates(reply.Obj("updates"));
        Say(reply.Str("message"), InfoBarSeverity.Success);
    }, "保存全局默认 FFmpeg 失败");
}
