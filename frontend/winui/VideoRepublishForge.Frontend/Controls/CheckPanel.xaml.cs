using System.Text.Json;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>One line of a check result: the row number, the words (repeated word / suspected spelling), the subtitle text.</summary>
public sealed class CheckItem
{
    public CheckItem(int number, string words, string text, string termText, IReadOnlyList<string> suggestions)
    {
        Number = number;
        Words = words;
        Text = text;
        TermText = termText;
        Suggestions = suggestions;
    }

    public int Number { get; }
    public string Words { get; }
    public string Text { get; }

    /// <summary>The word the add-term form starts from (the host's <c>term_text</c>).</summary>
    public string TermText { get; }
    public IReadOnlyList<string> Suggestions { get; }
    public string Description => Words.Length > 0 ? $"第 {Number} 行，{Words}：{Text}" : $"第 {Number} 行：{Text}";
}

/// <summary>
/// "检查字幕与人名" as the content of the translation page's modal dialog layer: the local check for duplicate cues, repeated words and
/// spelling (T04), the dictionary choice (T05) and handing a word over to the replacement or the proper-noun table (T06). The host owns the
/// check, its cancellation and the result; this control shows the host's state and sends commands. The page hosts it in its own layer (not
/// in a ContentDialog) so that the dialogs it opens itself (a decision about common words, the dictionary picker) can open over it.
/// "跳到该行" asks the page to close the dialog and show the row.
/// The add form refuses an empty target for a replacement (it would delete the matched text) and says when the source is already in the table.
/// </summary>
public sealed partial class CheckPanel : UserControl
{
    private static readonly (string Key, string Title)[] Kinds =
    {
        ("duplicate_cues", "重复字幕"), ("double_words", "重复词"), ("spelling", "拼写检查"),
    };

    private readonly Dictionary<string, ListView> _lists = new();
    private readonly Dictionary<string, List<CheckItem>> _items = new();
    private readonly TabSwitcher _switcher;
    private readonly DispatcherQueueTimer _existsTimer;
    private string _documentId = string.Empty;
    private string _statusKey = "idle";
    private string _addTable = string.Empty;
    private long _existsRequest;
    private int? _existingIndex;
    private string _existingTarget = string.Empty;
    private bool _busy;
    private bool _adding;

    public CheckPanel()
    {
        InitializeComponent();
        _lists["duplicate_cues"] = CuesList;
        _lists["double_words"] = DoublesList;
        _lists["spelling"] = SpellingList;
        foreach (var (key, _) in Kinds) _items[key] = new List<CheckItem>();
        _switcher = new TabSwitcher(Tabs, new UIElement[] { CuesPage, DoublesPage, SpellingPage });
        _switcher.Changed += _ => RefreshButtons();
        _existsTimer = DispatcherQueue.GetForCurrentThread().CreateTimer();
        _existsTimer.Interval = TimeSpan.FromMilliseconds(300);
        _existsTimer.IsRepeating = false;
        _existsTimer.Tick += async (_, _) => await CheckExistsAsync();
        ApplyTabTitles(null);
        RefreshButtons();
    }

    /// <summary>The user closed the dialog (the page hides its layer).</summary>
    public event Action? CloseRequested;

    /// <summary>The user wants a row shown in the table; the argument is its 1-based row number.</summary>
    public event Func<int, Task>? JumpRequested;

    public bool IsRunning => _statusKey is "running" or "stopping";

    /// <summary>Puts the keyboard focus on the first command when the dialog opens.</summary>
    public void FocusFirst() => RunButton.Focus(FocusState.Programmatic);

    /// <summary>Starts showing the check of one file: asks the host for its current state (a check may already be running or done).</summary>
    public async Task OpenAsync(string documentId, string title)
    {
        var changed = _documentId != documentId;
        _documentId = documentId;
        FileText.Text = $"文件：{title}。结果按当前内存中的字幕（含字段替换与行合并/删除）计算；字幕变化后结果会标为过期。";
        if (changed) CancelAdd();
        try { Apply((await App.Bridge!.RequestAsync("subtitles.check_state", new { })).Clone()); }
        catch (Exception ex) { PageKit.Show(Notice, $"读取检查状态失败：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
    }

    // ---- host state -----------------------------------------------------------------------------------------
    /// <summary>Shows a check state from the host (the answer of a command or a <c>subtitles.check_changed</c> event).</summary>
    public void Apply(JsonElement state)
    {
        _statusKey = state.Str("status", "idle");
        var counts = state.Obj("counts");
        var running = IsRunning;
        StatusText.Text = _statusKey switch
        {
            "done" => $"检查完成：重复字幕 {counts.Int("duplicate_cues")} 条，重复词 {counts.Int("double_words")} 条，疑似拼写 {counts.Int("spelling")} 个。",
            "idle" => "尚未检查。检查只在本地进行，不联网。",
            _ => state.Str("message"),
        };
        Working.IsActive = running;
        Working.Visibility = running ? Visibility.Visible : Visibility.Collapsed;
        PageKit.Show(Notice, string.Join("；", state.Items("diagnostics").Select(item => item.Str("message")).Take(3)), InfoBarSeverity.Warning);
        TruncatedText.Text = state.Bool("truncated") ? "结果很多，只显示每类前 1000 条。" : string.Empty;
        TruncatedText.Visibility = state.Bool("truncated") ? Visibility.Visible : Visibility.Collapsed;
        foreach (var (key, _) in Kinds)
        {
            var items = state.Items(key).Select(row => ToItem(key, row)).ToList();
            _items[key] = items;
            _lists[key].ItemsSource = items;
        }
        ApplyTabTitles(counts);
        RefreshButtons();
    }

    private static CheckItem ToItem(string key, JsonElement row)
    {
        var number = (int)row.Int("number");
        var term = row.Str("term_text");
        switch (key)
        {
            case "duplicate_cues":
                return new CheckItem(number, string.Empty, row.Str("text").Replace('\n', ' '), term, Array.Empty<string>());
            case "double_words":
                return new CheckItem(number, string.Join("、", row.Strings("words")), row.Str("text").Replace('\n', ' '), term, Array.Empty<string>());
            default:
            {
                var sample = row.Strings("samples").FirstOrDefault() ?? string.Empty;
                return new CheckItem(number, $"{row.Str("word")} ×{row.Int("count")}", sample.Replace('\n', ' '), term, row.Strings("suggestions"));
            }
        }
    }

    /// <summary>The tab texts carry the counts ("重复字幕 (3)"), from the host's totals when it sent them, else from what is shown.</summary>
    private void ApplyTabTitles(JsonElement? counts)
    {
        for (var i = 0; i < Kinds.Length; i++)
        {
            var (key, title) = Kinds[i];
            var count = counts is { ValueKind: JsonValueKind.Object } c && c.TryGet(key, out _) ? (int)c.Int(key) : _items[key].Count;
            _switcher.SetHeader(i, _statusKey == "idle" && count == 0 ? title : $"{title} ({count})");
        }
    }

    private (string Key, CheckItem Item)? Selection()
    {
        var index = Math.Max(0, _switcher.SelectedIndex);
        var key = Kinds[index].Key;
        return _lists[key].SelectedItem is CheckItem item ? (key, item) : null;
    }

    private void RefreshButtons()
    {
        var running = IsRunning;
        var selected = Selection() is not null && !running && _statusKey == "done";
        RunButton.Content = running ? "停止检查" : "开始检查";
        RunButton.IsEnabled = _statusKey != "stopping" && !_busy;
        JumpButton.IsEnabled = selected;
        GlossaryButton.IsEnabled = selected && !_adding;
        NounButton.IsEnabled = selected && !_adding;
        DictionariesButton.IsEnabled = !running;
    }

    private void OnResultSelectionChanged(object sender, SelectionChangedEventArgs e) => RefreshButtons();

    /// <summary>Double click = jump to the row (Qt: double click adds to the replacement table; here jumping is the harmless default).</summary>
    private async void OnResultDoubleTapped(object sender, DoubleTappedRoutedEventArgs e) => await JumpAsync();

    private void OnCloseClick(object sender, RoutedEventArgs e) => CloseRequested?.Invoke();

    // ---- run / stop -------------------------------------------------------------------------------------------
    private async void OnRunClick(object sender, RoutedEventArgs e)
    {
        _busy = true;
        RefreshButtons();
        try
        {
            var running = _statusKey == "running";
            var result = await App.Bridge!.RequestAsync(running ? "subtitles.check_stop" : "subtitles.check",
                running ? new { } : (object)new { document_id = _documentId }, mutation: true);
            Apply(result.Clone());
        }
        catch (Exception ex) { PageKit.Show(Notice, $"操作未完成：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
        finally { _busy = false; RefreshButtons(); }
    }

    private async void OnJumpClick(object sender, RoutedEventArgs e) => await JumpAsync();

    private async Task JumpAsync()
    {
        if (Selection() is not { } pick || JumpRequested is null) return;
        try { await JumpRequested((int)pick.Item.Number); }
        catch (Exception ex) { PageKit.Show(Notice, $"无法跳到该行：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
    }

    // ---- add a word to a table --------------------------------------------------------------------------------------
    private void OnAddGlossaryClick(object sender, RoutedEventArgs e) => BeginAdd("glossary");
    private void OnAddNounClick(object sender, RoutedEventArgs e) => BeginAdd("proper_nouns");

    private void BeginAdd(string table)
    {
        if (Selection() is not { } pick) return;
        _addTable = table;
        _adding = true;
        AddTitle.Text = table == "glossary" ? "加入字段替换表（规则含常用词时会先让你确认）" : "加入专有名词表";
        AddContext.Text = $"出现在第 {pick.Item.Number} 行：{pick.Item.Text}";
        SourceBox.Text = pick.Item.TermText;
        TargetBox.Header = table == "glossary" ? "替换为（不能为空）" : "译名（留空表示保持原样）";
        TargetBox.Text = table == "proper_nouns" ? pick.Item.TermText : string.Empty;
        // The suggestions are only a help: nothing is filled in until the user picks one (the first entry means "none").
        SuggestionBox.Items.Clear();
        SuggestionBox.Visibility = Visibility.Collapsed;
        if (pick.Key == "spelling") _ = LoadSuggestionsAsync(pick.Item);
        AddForm.Visibility = Visibility.Visible;
        ExistsText.Visibility = Visibility.Collapsed;
        RefreshAddState();
        RefreshButtons();
        _existsTimer.Stop();
        _ = CheckExistsAsync();
        SourceBox.Focus(FocusState.Programmatic);
        AddForm.StartBringIntoView();
    }

    private async Task LoadSuggestionsAsync(CheckItem item)
    {
        try
        {
            var found = item.Suggestions.ToList();
            if (found.Count == 0 && item.TermText.Length > 0)
                found = (await App.Bridge!.RequestAsync("subtitles.suggest", new { word = item.TermText })).Strings("suggestions").ToList();
            if (found.Count == 0 || !_adding) return;
            SuggestionBox.Items.Clear();
            SuggestionBox.Items.Add("（不使用建议）");
            foreach (var suggestion in found) SuggestionBox.Items.Add(suggestion);
            SuggestionBox.SelectedIndex = 0;
            SuggestionBox.Visibility = Visibility.Visible;
        }
        catch (Exception) { /* a missing suggestion must never block adding a word by hand */ }
    }

    private void OnSuggestionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (SuggestionBox.SelectedIndex > 0 && SuggestionBox.SelectedItem is string pick) TargetBox.Text = pick;
    }

    private void OnSourceChanged(object sender, TextChangedEventArgs e)
    {
        RefreshAddState();
        _existsTimer.Stop();
        _existsTimer.Start();
    }

    private void OnTargetChanged(object sender, TextChangedEventArgs e) => RefreshAddState();

    /// <summary>
    /// Asks the host whether the source is already in the chosen table (<c>terms.list</c> with the source as the query, compared by the
    /// same key the host uses), so the form can say "更新已有项" before anything is saved. A failed lookup only hides the hint.
    /// </summary>
    private async Task CheckExistsAsync()
    {
        var table = _addTable;
        var source = SourceBox.Text.Trim();
        var request = ++_existsRequest;
        _existingIndex = null;
        if (!_adding || source.Length == 0) { RefreshAddState(); return; }
        try
        {
            var listing = await App.Bridge!.RequestAsync("terms.list", new { table, query = source, limit = 500 });
            if (request != _existsRequest || !_adding) return;
            var key = TermDraftTable.RuleKey(source);
            foreach (var row in listing.Items("rows"))
            {
                if (TermDraftTable.RuleKey(row.Str("source")) != key) continue;
                _existingIndex = (int)row.Int("index");
                _existingTarget = row.Str("target");
                break;
            }
        }
        catch (Exception) { /* the hint is optional; saving still works and the host decides create or update */ }
        RefreshAddState();
    }

    private void RefreshAddState()
    {
        if (!_adding) return;
        var source = SourceBox.Text.Trim();
        var target = TargetBox.Text.Trim();
        var emptyTarget = _addTable == "glossary" && target.Length == 0;
        BlockedText.Text = emptyTarget ? "字段替换的目标不能为空：空目标会让替换把命中的文本直接删除。" : string.Empty;
        BlockedText.Visibility = emptyTarget ? Visibility.Visible : Visibility.Collapsed;
        if (_existingIndex is { } index && source.Length > 0)
        {
            ExistsText.Text = $"该原文已存在（第 {index + 1} 条），已有目标值：{(_existingTarget.Length == 0 ? "（空）" : _existingTarget)}。确认将更新这一条，不会新增。";
            ExistsText.Visibility = Visibility.Visible;
        }
        else ExistsText.Visibility = Visibility.Collapsed;
        SaveTermButton.Content = _existingIndex is not null && source.Length > 0 ? "更新已有项" : "保存到词表";
        SaveTermButton.IsEnabled = source.Length > 0 && !emptyTarget && !_busy;
    }

    private async void OnSaveTermClick(object sender, RoutedEventArgs e)
    {
        var table = _addTable;
        var source = SourceBox.Text.Trim();
        var target = TargetBox.Text.Trim();
        if (source.Length == 0 || (table == "glossary" && target.Length == 0)) { RefreshAddState(); return; }
        _busy = true;
        RefreshAddState();
        try
        {
            var result = await HostUi.RequestWithDecisionsAsync(XamlRoot, "subtitles.add_term",
                decision => HostUi.Args(("table", table), ("source", source), ("target", target), ("decision_id", decision)));
            if (result is null) PageKit.Show(Notice, "已取消，未保存。", InfoBarSeverity.Informational);
            else
            {
                CancelAdd();
                PageKit.Show(Notice, $"{(result.Value.Bool("created") ? "已新增" : "已更新")}{(table == "glossary" ? "字段替换" : "专有名词表")}：{source}。已打开的字幕会按新规则刷新。",
                    InfoBarSeverity.Success);
            }
        }
        catch (Exception ex) { PageKit.Show(Notice, $"保存未完成：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
        finally { _busy = false; RefreshAddState(); RefreshButtons(); }
    }

    private void OnCancelAddClick(object sender, RoutedEventArgs e) => CancelAdd();

    private void CancelAdd()
    {
        _adding = false;
        _existsTimer.Stop();
        ++_existsRequest;
        AddForm.Visibility = Visibility.Collapsed;
        RefreshButtons();
    }

    // ---- dictionaries ------------------------------------------------------------------------------------------------
    private async void OnDictionariesClick(object sender, RoutedEventArgs e)
    {
        try
        {
            var state = await App.Bridge!.RequestAsync("subtitles.dictionaries", new { });
            var installed = state.Items("installed").Select(item => item.Str("id")).ToList();
            var chosen = state.Strings("selected").ToHashSet();
            if (installed.Count == 0)
            {
                PageKit.Show(Notice, "没有找到已安装的 Hunspell 词典：请先在“设置 → 应用 → 工具与组件”中安装。", InfoBarSeverity.Warning);
                return;
            }
            var boxes = installed.Select(id => new CheckBox { Content = id, IsChecked = chosen.Contains(id) }).ToList();
            var panel = new StackPanel { Spacing = 4 };
            panel.Children.Add(PageKit.Muted("勾选参与拼写判断的词典；每多一套，检查就更慢。至少保留一套。"));
            foreach (var box in boxes) panel.Children.Add(box);
            var picker = HostUi.CreateDialog(XamlRoot, "拼写词典", new ScrollViewer { Content = panel, MaxHeight = 360 }, primary: "保存", close: "取消");
            if (await picker.ShowAsync() != ContentDialogResult.Primary) return;
            var selected = boxes.Where(box => box.IsChecked == true).Select(box => (string)box.Content).ToList();
            if (selected.Count == 0) { PageKit.Show(Notice, "至少需要选择一套词典。", InfoBarSeverity.Warning); return; }
            await HostSettings.UpdateAsync(new Dictionary<string, object?> { ["spell_dictionary_ids"] = selected });
            PageKit.Show(Notice, $"已保存拼写词典：{string.Join("、", selected)}。下次检查使用。", InfoBarSeverity.Success);
        }
        catch (Exception ex) { PageKit.Show(Notice, $"操作未完成：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
    }
}
