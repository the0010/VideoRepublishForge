using System.Text.Json;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using static VideoRepublishForge.Frontend.Infrastructure.PageKit;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// The entry form: fields with their counters, errors and candidate strips beside them, the category selector, tag chips, the
/// autosave pipeline (Q10) and the commands that change the open entry.
/// </summary>
public sealed partial class SubmissionPage
{
    private readonly SubmissionAutosave _autosave = new();
    private readonly DispatcherQueueTimer _autosaveTimer;
    private long _pendingSince;
    private bool _submitBusy;

    // category
    private CategoryTree _tree = CategoryTree.Empty;
    private CategoryTree _formTree = CategoryTree.Empty;
    private int _categoryTid;
    private bool _catSync;
    private readonly ComboBox _catParent = new() { PlaceholderText = "一级分区", HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly ComboBox _catChild = new() { PlaceholderText = "二级分区", HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly AutoSuggestBox _catSearch = new() { PlaceholderText = "搜索分区，例如“单机”", DisplayMemberPath = "Label", TextMemberPath = "Label" };

    // candidates (LLM suggestions) beside their fields
    private readonly StackPanel _catSuggest = new() { Spacing = 4 };
    private readonly StackPanel _tagSuggest = new() { Spacing = 4 };
    private readonly StackPanel _titleSuggest = new() { Spacing = 4 };
    private readonly List<(string Tag, Button Button)> _tagCandidates = new();
    // As in Qt, each field asks for its own suggestion: "推荐分区" under the category, "推荐标签" under the tags, "翻译标题" beside the translated title.
    private Button _recCategory = null!, _recTags = null!, _recTitle = null!;
    private readonly Dictionary<string, StackPanel> _suggestSlots = new()
    {
        ["category"] = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 },
        ["tags"] = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 },
        ["title"] = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 },
    };
    private string? _suggestKind;
    private readonly WrapPanel _suggestStatus = new() { HorizontalSpacing = 8, VerticalSpacing = 6 };
    private readonly ProgressRing _suggestRing = new() { Width = 16, Height = 16, Visibility = Visibility.Collapsed };
    private readonly TextBlock _suggestText = new() { TextWrapping = TextWrapping.Wrap, VerticalAlignment = VerticalAlignment.Center };
    private Button _suggestCancel = null!, _suggestRetry = null!, _suggestDismiss = null!;
    private Button _titleFollow = null!, _descFollow = null!;
    private readonly TextBlock _resumeNote = new() { TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true, Visibility = Visibility.Collapsed };
    private ScrollViewer _formScroll = null!;
    private EmptyState _formEmpty = null!;
    private HashSet<string> _hostIssueFields = new();

    private static TextBox Field(string name, bool multiline = false)
    {
        var box = new TextBox();
        if (multiline)
        {
            box.AcceptsReturn = true;
            box.TextWrapping = TextWrapping.Wrap;
            box.MinHeight = 90;
            box.MaxHeight = 220;
        }
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(box, name);
        return box;
    }

    /// <summary>A Qt-style form row: the label on the left, its input, actions and field messages in one right column.</summary>
    private static Grid Labeled(string label, UIElement input, UIElement? right = null, params UIElement[] below)
    {
        var row = new Grid { ColumnSpacing = 12 };
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(104) });
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        row.Children.Add(new TextBlock { Text = label, Style = (Style)Application.Current.Resources["VrfBodyTextStyle"],
            TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 6, 0, 0), VerticalAlignment = VerticalAlignment.Top });
        var stack = new StackPanel { Spacing = 4 };
        stack.Children.Add(input);
        if (right is FrameworkElement actions) { actions.HorizontalAlignment = HorizontalAlignment.Right; stack.Children.Add(actions); }
        foreach (var item in below) stack.Children.Add(item);
        Grid.SetColumn(stack, 1); row.Children.Add(stack);
        return row;
    }

    private Button CopyButton(Func<string> text, string what)
    {
        var button = new Button { Content = IconBinding.Glyph("Copy", 14), Style = (Style)Application.Current.Resources["VrfSubtleButtonStyle"], Padding = new Thickness(6, 2, 6, 2) };
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(button, $"复制{what}");
        ToolTipService.SetToolTip(button, $"复制{what}");
        button.Click += (_, _) => CopyText(text(), what);
        return button;
    }

    // ---- the form ---------------------------------------------------------------------------
    private UIElement BuildForm()
    {
        _catParent.DisplayMemberPath = "Name";
        _catChild.DisplayMemberPath = "ChildName";
        _catParent.SelectionChanged += (_, _) => { if (!_catSync) OnCategoryParentChosen(); };
        _catChild.SelectionChanged += (_, _) => { if (!_catSync && _catChild.SelectedItem is CategoryRow row) SetCategory(row.Tid, user: true, resync: false); };
        _catSearch.QueryIcon = IconBinding.Glyph("Search", 14);
        _catSearch.TextChanged += (box, args) =>
        {
            if (args.Reason == AutoSuggestionBoxTextChangeReason.UserInput) box.ItemsSource = _formTree.Search(box.Text).ToList();
        };
        _catSearch.SuggestionChosen += (_, args) => { if (args.SelectedItem is CategoryRow row) ChooseSearched(row); };
        _catSearch.QuerySubmitted += (box, args) =>
        {
            var row = args.ChosenSuggestion as CategoryRow ?? _formTree.Search(args.QueryText).FirstOrDefault();
            if (row is not null) ChooseSearched(row);
        };
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_catParent, "一级分区");
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_catChild, "二级分区");
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_catSearch, "搜索分区");

        _titleFollow = Subtle("重新跟随模板", async (_, _) => await ReapplyAsync("title"));
        _descFollow = Subtle("重新跟随模板", async (_, _) => await ReapplyAsync("desc"));
        var browseCover = Btn("选择封面…", async (_, _) => await PickCoverAsync(), icon: "Photo");
        var clearCover = Btn("清除", (_, _) => _cover.Text = string.Empty);
        var coverGrid = new Grid { ColumnSpacing = 8 };
        coverGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        coverGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        var coverButtons = Row(browseCover, clearCover);
        Grid.SetColumn(coverButtons, 1);
        coverGrid.Children.Add(_cover); coverGrid.Children.Add(coverButtons);
        _cover.PlaceholderText = "留空则由 B 站截取";

        _sourceRow.Children.Add(Labeled("转载来源", _source, null, _sourceHint, IssueLabel("source")));

        _suggestCancel = Btn("取消请求", async (_, _) => await DismissAsync());
        _suggestRetry = Btn("重试", async (_, _) => await RecommendAsync());
        _suggestDismiss = Btn("放弃这些建议", async (_, _) => await DismissAsync());
        _suggestCancel.Visibility = _suggestRetry.Visibility = _suggestDismiss.Visibility = Visibility.Collapsed;
        _recCategory = Btn("推荐分区", async (_, _) => await RecommendAsync("category"));
        _recTags = Btn("推荐标签", async (_, _) => await RecommendAsync("tags"));
        _recTitle = Btn("翻译标题", async (_, _) => await RecommendAsync("title"));
        ToolTipService.SetToolTip(_recCategory, "调用翻译 API（可能产生费用），结果只作候选");
        ToolTipService.SetToolTip(_recTags, "调用翻译 API（可能产生费用），结果只作候选");
        ToolTipService.SetToolTip(_recTitle, "调用翻译 API（可能产生费用），结果只作候选");
        foreach (var child in new UIElement[] { _suggestRing, _suggestText, _suggestCancel, _suggestRetry, _suggestDismiss }) _suggestStatus.Children.Add(child);
        _suggestSlots["category"].Children.Add(_suggestStatus);
        var categoryActions = Row(_recCategory, _suggestSlots["category"]);
        var tagActions = Row(_recTags, _suggestSlots["tags"]);

        _addSubtitleButton = Btn("添加字幕…", async (_, _) => await AddSubtitleAsync());
        var subtitleSection = new StackPanel { Spacing = 8 };
        subtitleSection.Children.Add(_subtitleRows);
        subtitleSection.Children.Add(_subtitleHint);
        subtitleSection.Children.Add(Row(_addSubtitleButton, Btn("重新查找同名封面与字幕", async (_, _) => await RefreshMediaAsync())));
        subtitleSection.Children.Add(IssueLabel("subtitles"));
        subtitleSection.Children.Add(_mediaNote);

        var copyAll = Btn("全部复制", (_, _) => CopyAll());
        ToolTipService.SetToolTip(copyAll, "把来源信息、标签、分区、标题和简介一起复制到剪贴板");
        var source = new StackPanel
        {
            Spacing = 8,
            Children =
            {
                Section("来源信息"),
                copyAll,
                Labeled("原标题", _sTitle, CopyButton(() => _sTitle.Text, "原标题")),
                Labeled("原视频 URL", _sUrl, CopyButton(() => _sUrl.Text, "原视频链接")),
                Labeled("翻译后标题", _sTranslated, Row(_recTitle, CopyButton(() => _sTranslated.Text, "翻译后标题")), _suggestSlots["title"], _titleSuggest),
                Labeled("上传者", _sUploader, CopyButton(() => _sUploader.Text, "上传者")),
                Labeled("原简介", _sDesc, CopyButton(() => _sDesc.Text, "原简介")),
            },
        };

        _validationPanel.Children.Add(Section("校验详情"));
        _validationPanel.Children.Add(_validation);

        _videoPath.IsReadOnly = true;
        _videoPath.PlaceholderText = "未选择视频文件";
        var media = new StackPanel { Spacing = 8 };
        media.Children.Add(Section("视频与字幕"));
        media.Children.Add(Labeled("视频文件", _videoPath, null, IssueLabel("video")));
        media.Children.Add(Labeled("CC 字幕", subtitleSection));

        var submissionHeading = new Grid { ColumnSpacing = 8 };
        submissionHeading.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        submissionHeading.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        var headingText = Section("稿件信息"); headingText.VerticalAlignment = VerticalAlignment.Center;
        var templateSettings = Btn("模板与标签组设置", (_, _) => SettingsRouteRequested?.Invoke("submission-template"));
        Grid.SetColumn(templateSettings, 1);
        submissionHeading.Children.Add(headingText); submissionHeading.Children.Add(templateSettings);

        var form = new StackPanel { Spacing = 16, HorizontalAlignment = HorizontalAlignment.Stretch };
        form.Children.Add(_resumeNote);
        form.Children.Add(media);
        form.Children.Add(Divider());
        form.Children.Add(source);
        form.Children.Add(Divider());
        form.Children.Add(submissionHeading);
        form.Children.Add(Labeled("封面图片", coverGrid, null, IssueLabel("cover")));
        form.Children.Add(Labeled("标题", _title, Row(_titleMark, _titleFollow, _titleCount, CopyButton(() => _title.Text, "标题")),
            IssueLabel("title")));
        form.Children.Add(Labeled("一级分区", _catParent));
        form.Children.Add(Labeled("投稿分区", _catChild, null, _catSearch, IssueLabel("category"), categoryActions, _catSuggest));
        _copyright.Header = null;
        form.Children.Add(Labeled("版权类型", _copyright, null, IssueLabel("copyright")));
        form.Children.Add(_sourceRow);
        form.Children.Add(Labeled("标签", _tags, Row(_tagCount, CopyButton(() => _tags.Text, "标签")),
            _tagChips, IssueLabel("tags"), tagActions, _tagSuggest, Row(_tagGroup, Btn("追加标签组", async (_, _) => await ApplyTagGroupAsync()))));
        form.Children.Add(Labeled("简介", _desc, Row(_descMark, _descFollow, _descCount, CopyButton(() => _desc.Text, "简介")), IssueLabel("description")));
        form.Children.Add(Labeled("动态文案（可选）", _dynamic));
        form.Children.Add(Labeled("字幕设置", _openSubtitle));
        form.Children.Add(_validationPanel);
        _formScroll = new ScrollViewer
        {
            Content = form, Padding = new Thickness(16, 12, 16, 16), VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
            HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled, HorizontalScrollMode = ScrollMode.Disabled,
        };
        ApplyCopyrightState();
        return _formScroll;
    }

    private void ChooseSearched(CategoryRow row)
    {
        SetCategory(row.Tid, user: true);
        DispatcherQueue.TryEnqueue(() => { _catSearch.Text = string.Empty; _catSearch.ItemsSource = null; });
    }

    // ---- category -----------------------------------------------------------------------------
    private void SetCategory(int tid, bool user, bool resync = true)
    {
        _categoryTid = tid;
        if (resync) SyncCategoryControls();
        else _formTree = _tree.WithCurrent(tid);
        if (user) MarkDirty();
    }

    /// <summary>Shows the entry's category in the two boxes (and keeps "TID n（当前）" for one the list no longer has).</summary>
    private void SyncCategoryControls()
    {
        _catSync = true;
        try
        {
            _formTree = _tree.WithCurrent(_categoryTid);
            _catParent.ItemsSource = _formTree.Groups.ToList();
            if (_formTree.Locate(_categoryTid) is { } hit)
            {
                _catParent.SelectedItem = _catParent.ItemsSource is IEnumerable<CategoryGroup> groups ? groups.FirstOrDefault(g => ReferenceEquals(g, hit.Group)) : null;
                FillChildren(hit.Group);
                _catChild.SelectedItem = hit.Group.Standalone ? null : hit.Row;
            }
            else
            {
                _catParent.SelectedItem = null;
                _catChild.ItemsSource = null;
                _catChild.IsEnabled = _formTree.Groups.Count > 0;
            }
        }
        finally { _catSync = false; }
    }

    private void FillChildren(CategoryGroup group)
    {
        _catChild.ItemsSource = group.Rows.ToList();
        _catChild.IsEnabled = !group.Standalone;
        _catChild.PlaceholderText = group.Standalone ? "（无二级分区）" : "请选择二级分区";
    }

    private void OnCategoryParentChosen()
    {
        if (_catParent.SelectedItem is not CategoryGroup group) return;
        var current = _formTree.Locate(_categoryTid);
        if (current is { } hit && ReferenceEquals(hit.Group, group)) return;
        _catSync = true;
        try { FillChildren(group); _catChild.SelectedItem = null; }
        finally { _catSync = false; }
        // A first-level category without children is chosen by itself; otherwise the choice waits for the second level.
        if (group.Standalone) SetCategory(group.Rows[0].Tid, user: true, resync: false);
    }

    // ---- editing state ------------------------------------------------------------------------
    private void SetEntryEnabled(bool enabled)
    {
        foreach (var control in new Control[] { _title, _desc, _catParent, _catChild, _catSearch, _tags, _tagGroup, _copyright, _source, _cover, _dynamic, _openSubtitle, _sTitle, _sUrl, _sTranslated, _sUploader, _sDesc })
            control.IsEnabled = enabled;
        SetRecommendEnabled(enabled && !_current.Bool("recommending"));
        _formScroll.IsEnabled = enabled;
        _formScroll.Visibility = enabled ? Visibility.Visible : Visibility.Collapsed;
        _formEmpty.Visibility = enabled ? Visibility.Collapsed : Visibility.Visible;
        UpdateCommandBar();
    }

    private void ClearForm()
    {
        _loading = true;
        foreach (var box in new[] { _title, _desc, _tags, _source, _cover, _dynamic, _sTitle, _sUrl, _sTranslated, _sUploader, _sDesc }) box.Text = string.Empty;
        _subtitleRows.Children.Clear(); _subtitleEditors.Clear(); _validation.Text = string.Empty; _entryHeader.Text = "请先添加视频"; _entrySubline.Text = _entryOtherTitle.Text = _videoPath.Text = string.Empty;
        _catSuggest.Children.Clear(); _tagSuggest.Children.Clear(); _titleSuggest.Children.Clear(); _tagCandidates.Clear();
        _titleCount.Text = _descCount.Text = _mediaNote.Text = _titleMark.Text = _descMark.Text = _subtitleHint.Text = string.Empty;
        _resumeNote.Visibility = Visibility.Collapsed;
        _categoryTid = 0; SyncCategoryControls(); RebuildChips();
        ClearIssues();
        _autosaveTimer.Stop(); _pendingSince = 0; _autosave.Reset();
        _loading = false; _dirty = false; SetEntryEnabled(false);
    }

    private async Task OnEntrySelectedAsync()
    {
        if (_loading || _entryList.SelectedItem is not SubmissionEntryItem item) return;
        var selection = _editState.Selected(item.Id, _currentId);
        if (item.Id == _currentId) return;
        var previous = _currentId;
        var saved = !_dirty || previous is null || await ApplyEditsAsync(announce: false, expectedId: previous);
        if (!_editState.CanSwitch(selection, saved))
        {
            if (!saved && _editState.IsLatestSelection(selection))
            {
                _editState.FinishSelection(selection);
                RestoreCurrentSelection();
            }
            return;
        }
        try { await LoadEntryAsync(item.Id); }
        finally
        {
            if (_editState.IsLatestSelection(selection))
            {
                _editState.FinishSelection(selection);
                if (_currentId != item.Id) RestoreCurrentSelection();
            }
        }
    }

    /// <summary>An edit: remembered for the late-response rule, and the autosave debounce starts again.</summary>
    private void MarkDirty()
    {
        _dirty = true;
        _editState.Edited();
        _autosave.Edited();
        ScheduleAutosave();
        UpdateCommandBar();
    }

    private void ScheduleAutosave()
    {
        if (_currentId is null) return;
        if (_pendingSince == 0) _pendingSince = Environment.TickCount64;
        _autosaveTimer.Stop();
        _autosaveTimer.Interval = TimeSpan.FromMilliseconds(Math.Max(1, SubmissionAutosave.DelayMs(Environment.TickCount64 - _pendingSince)));
        _autosaveTimer.Start();
    }

    private async Task AutosaveAsync()
    {
        _autosaveTimer.Stop();
        if (_currentId is null || !_autosave.NeedsSave || _submitBusy) return;
        _pendingSince = 0;
        await ApplyEditsAsync(announce: false, expectedId: _currentId, auto: true);
    }

    private sealed record FormSnapshot(string Title, string Description, string Tags, string Source, string Cover,
        string Dynamic, bool OpenSubtitle, int Copyright, string? Category, string SourceTitle, string SourceUrl,
        string SourceTranslated, string SourceUploader, string SourceDescription, (string Path, string Language)[] Subtitles);

    private FormSnapshot CaptureForm() => new(_title.Text, _desc.Text, _tags.Text, _source.Text, _cover.Text,
        _dynamic.Text, _openSubtitle.IsOn, _copyright.SelectedIndex, _categoryTid > 0 ? _categoryTid.ToString() : null,
        _sTitle.Text, _sUrl.Text, _sTranslated.Text, _sUploader.Text, _sDesc.Text,
        _subtitleEditors.Select(e => (e.Path.Text, (e.Language.SelectedItem as ChoiceItem)?.Value ?? string.Empty)).ToArray());

    private static void SetText(TextBox box, string value) { if (box.Text != value) box.Text = value; }

    // Accept host-derived fields, but reapply only fields edited after the request snapshot.
    private void FillPreservingLaterEdits(JsonElement detail, FormSnapshot before)
    {
        var after = CaptureForm();
        FillForm(detail.Clone());
        _loading = true;
        _title.Text = SubmissionEditState.MergeField(before.Title, after.Title, _title.Text);
        _desc.Text = SubmissionEditState.MergeField(before.Description, after.Description, _desc.Text);
        if (after.Tags != before.Tags) _tags.Text = after.Tags;
        if (after.Source != before.Source) _source.Text = after.Source;
        if (after.Cover != before.Cover) _cover.Text = after.Cover;
        if (after.Dynamic != before.Dynamic) _dynamic.Text = after.Dynamic;
        if (after.OpenSubtitle != before.OpenSubtitle) _openSubtitle.IsOn = after.OpenSubtitle;
        if (after.Copyright != before.Copyright) _copyright.SelectedIndex = after.Copyright;
        if (after.Category != before.Category) SetCategory(int.TryParse(after.Category, out var tid) ? tid : 0, user: false);
        if (after.SourceTitle != before.SourceTitle) _sTitle.Text = after.SourceTitle;
        if (after.SourceUrl != before.SourceUrl) _sUrl.Text = after.SourceUrl;
        if (after.SourceTranslated != before.SourceTranslated) _sTranslated.Text = after.SourceTranslated;
        if (after.SourceUploader != before.SourceUploader) _sUploader.Text = after.SourceUploader;
        if (after.SourceDescription != before.SourceDescription) _sDesc.Text = after.SourceDescription;
        if (!after.Subtitles.SequenceEqual(before.Subtitles))
        {
            _subtitleRows.Children.Clear(); _subtitleEditors.Clear();
            foreach (var subtitle in after.Subtitles) AddSubtitleRow(subtitle.Path, subtitle.Language);
            if (after.Subtitles.Length == 0) _subtitleRows.Children.Add(Muted("未附带字幕。"));
        }
        _loading = false;
        MarkDirty();
        UpdateCounts();
        RebuildChips();
    }

    private void RestoreCurrentSelection()
    {
        _loading = true;
        _entryList.SelectedItem = _entries.FirstOrDefault(e => e.Id == _currentId);
        _loading = false;
    }

    private async Task LoadEntryAsync(string entryId)
    {
        try
        {
            var version = _editState.EditVersion;
            var previous = _currentId;
            var selection = _editState.SelectionVersion;
            var detail = (await App.Bridge!.RequestAsync("submission.entry", new { entry_id = entryId })).Clone();
            if (_entryList.SelectedItem is not SubmissionEntryItem selected || selected.Id != entryId || !_editState.IsLatestSelection(selection) || !_editState.CanApply(previous, _currentId, version) || _dirty)
            {
                if (_editState.IsLatestSelection(selection) && previous == _currentId && _dirty) RestoreCurrentSelection();
                return;
            }
            if (previous != entryId) _suggestKind = null;
            _currentId = entryId;
            FillForm(detail);
        }
        catch (Exception ex) { Show(_notice, $"读取稿件失败：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
    }

    /// <summary>Throws the form's unsaved edits away and shows the host's copy again (after a conflict).</summary>
    private async Task ReloadCurrentAsync()
    {
        if (_currentId is not { } id) return;
        _dirty = false;
        _editState.Edited();
        await LoadEntryAsync(id);
    }

    /// <summary>Fills the whole form from the host's detail of an entry (switching entries, a host-side change, a command that rewrote fields).</summary>
    private void FillForm(JsonElement d)
    {
        _current = d;
        _loadedRevision = d.Int("revision");
        _loading = true;
        try
        {
            var meta = d.Obj("meta");
            SetText(_title, meta.Str("title")); SetText(_desc, meta.Str("desc")); SetText(_tags, SubmissionFormText.JoinTags(meta.Strings("tags")));
            SetText(_source, meta.Str("source")); SetText(_cover, meta.Str("cover_path")); SetText(_dynamic, meta.Str("dynamic"));
            _openSubtitle.IsOn = meta.Bool("open_subtitle");
            _copyright.SelectedIndex = meta.Int("copyright", 2) == 1 ? 0 : 1;
            _categoryTid = (int)meta.Int("tid");
            SyncCategoryControls();
            var source = d.Obj("source");
            SetText(_sTitle, source.Str("title")); SetText(_sUrl, source.Str("url")); SetText(_sTranslated, source.Str("translated_title"));
            SetText(_sUploader, source.Str("uploader")); SetText(_sDesc, source.Str("description"));
            BuildSubtitleRows(d.Items("subtitles"));
            ApplyEntryTexts(d);
            ShowValidation(d.Obj("validation"));
            ShowSuggestion(d.Obj("suggestion"), d.Bool("recommending"));
        }
        finally { _loading = false; }
        _dirty = false;
        _autosaveTimer.Stop(); _pendingSince = 0; _autosave.Loaded(_loadedRevision);
        UpdateCounts();
        RebuildChips();
        ApplyCopyrightState();
        SetEntryEnabled(true);
        SchedulePreview();
    }

    /// <summary>What does not come from an input: the heading, the follow marks, the note about files, a task that was loaded back.</summary>
    private void ApplyEntryTexts(JsonElement d)
    {
        UpdateEntrySummary();
        _videoPath.Text = d.Str("video_path");
        _mediaNote.Text = d.Str("media_note");
        var follow = d.Obj("follow");
        _titleMark.Text = follow.Bool("title") ? "跟随模板" : "手动编辑";
        _descMark.Text = follow.Bool("desc") ? "跟随模板" : "手动编辑";
        _titleFollow.Visibility = follow.Bool("title") ? Visibility.Collapsed : Visibility.Visible;
        _descFollow.Visibility = follow.Bool("desc") ? Visibility.Collapsed : Visibility.Visible;
        // An entry loaded back from a failed task: the video part is already at the site, and a task whose result is unknown says so.
        var resume = d.Obj("resume");
        var lines = new List<string>();
        if (resume.ValueKind == JsonValueKind.Object)
        {
            if (resume.Str("published_hint").Length > 0) lines.Add(resume.Str("published_hint"));
            if (resume.Bool("has_resume")) lines.Add("视频已传到 B 站：修改后重新提交不会重复上传视频。");
        }
        _resumeNote.Text = string.Join("\n", lines);
        _resumeNote.Style = (Style)Application.Current.Resources[resume.Str("published_hint").Length > 0 ? "VrfWarningTextStyle" : "VrfMutedTextStyle"];
        _resumeNote.Visibility = lines.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    private void UpdateEntrySummary()
    {
        if (_currentId is null) return;
        var title = _title.Text.Trim();
        var sourceTitle = _sTitle.Text.Trim();
        _entryHeader.Text = title.Length > 0 ? title : sourceTitle.Length > 0 ? sourceTitle : "未命名稿件";
        ToolTipService.SetToolTip(_entryHeader, _entryHeader.Text);
        _entrySubline.Text = _current.Str("video_name").Length > 0 ? $"视频：{_current.Str("video_name")}" : "未选择视频文件";
        ToolTipService.SetToolTip(_entrySubline, _current.Str("video_path"));
        _entryOtherTitle.Text = title.Length > 0 ? $"原标题：{(sourceTitle.Length > 0 ? sourceTitle : "未填写")}" : "稿件标题：未填写";
        ToolTipService.SetToolTip(_entryOtherTitle, sourceTitle);
    }

    /// <summary>
    /// The host's answer to an autosave. It must not move the user's caret or take back what was typed since: a field is written only when
    /// its text still is what was sent AND the host holds something else (normalised text), and the reply never replaces the whole form.
    /// </summary>
    private void ApplyEcho(JsonElement d, FormSnapshot sent)
    {
        _current = d;
        _loadedRevision = d.Int("revision");
        var now = CaptureForm();
        var meta = d.Obj("meta");
        _loading = true;
        try
        {
            if (now.Title == sent.Title) SetText(_title, meta.Str("title"));
            if (now.Description == sent.Description) SetText(_desc, meta.Str("desc"));
            if (now.Tags == sent.Tags && !SubmissionFormText.ParseTags(_tags.Text).SequenceEqual(meta.Strings("tags")))
                SetText(_tags, SubmissionFormText.JoinTags(meta.Strings("tags")));
            if (now.Source == sent.Source) SetText(_source, meta.Str("source"));
            if (now.Cover == sent.Cover && _cover.Text.Trim() != meta.Str("cover_path")) SetText(_cover, meta.Str("cover_path"));
            if (now.Dynamic == sent.Dynamic) SetText(_dynamic, meta.Str("dynamic"));
            if (now.Category == sent.Category && _categoryTid != (int)meta.Int("tid")) { _categoryTid = (int)meta.Int("tid"); SyncCategoryControls(); }
            if (now.Copyright == sent.Copyright) { var index = meta.Int("copyright", 2) == 1 ? 0 : 1; if (_copyright.SelectedIndex != index) _copyright.SelectedIndex = index; }
            var hostSubtitles = d.Items("subtitles").Select(s => (s.Str("path"), s.Str("lan"))).ToArray();
            if (now.Subtitles.SequenceEqual(sent.Subtitles) && !now.Subtitles.SequenceEqual(hostSubtitles)) BuildSubtitleRows(d.Items("subtitles"));
            var source = d.Obj("source");
            if (now.SourceTitle == sent.SourceTitle) SetText(_sTitle, source.Str("title"));
            if (now.SourceUrl == sent.SourceUrl) SetText(_sUrl, source.Str("url"));
            if (now.SourceTranslated == sent.SourceTranslated) SetText(_sTranslated, source.Str("translated_title"));
            if (now.SourceUploader == sent.SourceUploader) SetText(_sUploader, source.Str("uploader"));
            if (now.SourceDescription == sent.SourceDescription) SetText(_sDesc, source.Str("description"));
        }
        finally { _loading = false; }
        ApplyEntryTexts(d);
        ShowValidation(d.Obj("validation"));
        ShowSuggestion(d.Obj("suggestion"), d.Bool("recommending"));
        UpdateCounts();
        RebuildChips();
        SetRecommendEnabled(!d.Bool("recommending"));
        SchedulePreview();
    }

    private void ApplyCopyrightState()
    {
        var reprint = _copyright.SelectedIndex == 1;
        _sourceRow.Visibility = reprint ? Visibility.Visible : Visibility.Collapsed;
        _sourceHint.Text = reprint && _source.Text.Trim().Length == 0 ? "转载稿件必须填写来源；留空时保存会使用原视频链接。" : string.Empty;
    }

    private void UpdateCounts()
    {
        UpdateEntrySummary();
        var limits = _options.Obj("limits");
        var titleLimit = (int)limits.Int("title", 80);
        var title = _title.Text.Trim().Length;
        _titleCount.Text = SubmissionFormText.TitleCount(title, titleLimit);
        var descLimit = (int)limits.Int("description", 2000);
        var desc = _desc.Text.Count(c => !char.IsWhiteSpace(c));
        _descCount.Text = SubmissionFormText.DescriptionCount(desc, descLimit);
        var tagLimit = (int)limits.Int("tag_count", 10);
        var tags = SubmissionFormText.ParseTags(_tags.Text).Count;
        _tagCount.Text = SubmissionFormText.TagCount(tags, tagLimit);
        _titleCount.Style = CountStyle(title > titleLimit);
        _descCount.Style = CountStyle(desc > descLimit);
        _tagCount.Style = CountStyle(tags > tagLimit);
        _overLimit = new HashSet<string>();
        if (title > titleLimit) _overLimit.Add("title");
        if (desc > descLimit) _overLimit.Add("description");
        if (tags > tagLimit) _overLimit.Add("tags");
        ApplyCopyrightState();
        ApplyFieldStates();
    }

    private HashSet<string> _overLimit = new();

    private static Style CountStyle(bool over) => (Style)Application.Current.Resources[over ? "VrfDangerTextStyle" : "VrfMutedTextStyle"];

    // ---- tags as chips ------------------------------------------------------------------------
    private void RebuildChips()
    {
        _tagChips.Children.Clear();
        var tags = SubmissionFormText.ParseTags(_tags.Text);
        var limit = (int)_options.Obj("limits").Int("tag_count", 10);
        for (var i = 0; i < tags.Count; i++)
        {
            var tag = tags[i];
            var face = new Grid { ColumnSpacing = 6 };
            face.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            face.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            face.Children.Add(new TextBlock { Text = tag, VerticalAlignment = VerticalAlignment.Center });
            var close = IconBinding.Glyph("Cancel", 10);
            Grid.SetColumn(close, 1);
            face.Children.Add(close);
            var chip = new Button { Content = face, Padding = new Thickness(10, 3, 8, 3), MinHeight = 0, CornerRadius = new CornerRadius(14) };
            if (limit > 0 && i >= limit) chip.BorderBrush = ThemeBrush("VrfDangerBrush");
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(chip, $"移除标签 {tag}");
            ToolTipService.SetToolTip(chip, "点击移除这个标签");
            chip.Click += (_, _) => _tags.Text = SubmissionFormText.RemoveTag(_tags.Text, tag);
            _tagChips.Children.Add(chip);
        }
        _tagChips.Visibility = tags.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
        var present = tags.ToHashSet(StringComparer.OrdinalIgnoreCase);
        foreach (var (tag, button) in _tagCandidates) button.IsEnabled = !present.Contains(tag);
    }

    // ---- validation beside the fields ---------------------------------------------------------------
    private void ShowValidation(JsonElement validation)
    {
        var errors = validation.Strings("errors");
        var warnings = validation.Strings("warnings");
        _errorCount = errors.Count;
        _warningCount = warnings.Count;
        _validation.Text = errors.Count > 0 ? "请修正以下问题：\n" + string.Join("\n", errors.Select(e => "· " + e))
            : warnings.Count > 0 ? "可以提交。提示：\n" + string.Join("\n", warnings.Select(e => "· " + e)) : string.Empty;
        _validationPanel.Visibility = errors.Count + warnings.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
        ShowIssues(validation, errors.Count);
        UpdateCommandBar();
    }

    private TextBlock IssueLabel(string field)
    {
        var label = new TextBlock
        {
            TextWrapping = TextWrapping.Wrap, Visibility = Visibility.Collapsed, IsTextSelectionEnabled = true,
            Style = (Style)Application.Current.Resources["VrfDangerTextStyle"],
        };
        _issueLabels[field] = label;
        return label;
    }

    private void ClearIssues()
    {
        foreach (var label in _issueLabels.Values) { label.Text = string.Empty; label.Visibility = Visibility.Collapsed; }
        _issueFields = new List<string>(); _issueCursor = 0; _errorCount = 0; _warningCount = 0;
        _hostIssueFields = new HashSet<string>();
        _validationPanel.Visibility = Visibility.Collapsed;
        ApplyFieldStates();
        UpdateCommandBar();
    }

    private void ShowIssues(JsonElement validation, int errorCount)
    {
        foreach (var label in _issueLabels.Values) { label.Text = string.Empty; label.Visibility = Visibility.Collapsed; }
        foreach (var group in validation.Items("issues").GroupBy(i => i.Str("field")))
        {
            if (!_issueLabels.TryGetValue(group.Key, out var label)) continue;
            label.Text = "待修正：" + string.Join("\n", group.Select(i => i.Str("message")));
            label.Visibility = Visibility.Visible;
        }
        _issueFields = validation.Strings("issue_fields").ToList();
        _hostIssueFields = _issueFields.ToHashSet();
        _issueCursor = 0;
        ApplyFieldStates();
    }

    private IEnumerable<Control> FieldControls(string field) => field switch
    {
        "title" => new Control[] { _title }, "description" => new Control[] { _desc }, "tags" => new Control[] { _tags },
        "source" => new Control[] { _source }, "cover" => new Control[] { _cover }, "category" => new Control[] { _catParent, _catChild },
        _ => Array.Empty<Control>(),
    };

    /// <summary>A field with a problem (from the host's validation, or over its limit right now) gets the error border, not only a line of text.</summary>
    private void ApplyFieldStates()
    {
        foreach (var field in new[] { "title", "description", "tags", "source", "cover", "category" })
        {
            var error = _hostIssueFields.Contains(field) || _overLimit.Contains(field);
            foreach (var control in FieldControls(field))
            {
                if (error) control.BorderBrush = ThemeBrush("VrfDangerBrush");
                else control.ClearValue(Control.BorderBrushProperty);
            }
        }
    }

    private FrameworkElement? IssueTarget(string field) => field switch
    {
        "video" => _videoPath, "cover" => _cover, "title" => _title, "category" => _catParent, "copyright" => _copyright,
        "source" => _source, "tags" => _tags, "description" => _desc,
        "subtitles" => _subtitleEditors.Count > 0 ? _subtitleEditors[0].Path : _addSubtitleButton,
        _ => _validationPanel,
    };

    /// <summary>Moves keyboard focus to the next field that failed validation (wraps around).</summary>
    private void FocusNextIssue()
    {
        if (_issueFields.Count == 0) return;
        var field = _issueFields[_issueCursor % _issueFields.Count];
        _issueCursor++;
        var target = IssueTarget(field);
        if (target is null) return;
        ShowWorkspaceView(false);
        target.StartBringIntoView();
        if (target is Control control) control.Focus(FocusState.Programmatic);
    }

    // ---- P04: copy ---------------------------------------------------------------------------------
    private void CopyText(string text, string what)
    {
        try
        {
            var package = new Windows.ApplicationModel.DataTransfer.DataPackage();
            package.SetText(text);
            Windows.ApplicationModel.DataTransfer.Clipboard.SetContent(package);
            Notify("submission-copy", $"已复制{what}。", InfoBarSeverity.Success);
        }
        catch (Exception ex) { Show(_notice, $"复制失败：{ex.Message}", InfoBarSeverity.Error); }
    }

    private void CopyAll()
    {
        var categoryLabel = _formTree.Locate(_categoryTid)?.Row.Label ?? string.Empty;
        var lines = new[]
        {
            $"原标题: {_sTitle.Text}", $"原视频 URL: {_sUrl.Text}", $"翻译后标题: {_sTranslated.Text}", $"上传者: {_sUploader.Text}",
            "原简介:", _sDesc.Text, string.Empty, "标签预览:", _tags.Text, "分区预览:", categoryLabel, string.Empty,
            "标题预览:", _title.Text, string.Empty, "简介预览:", _desc.Text,
        };
        CopyText(string.Join("\n", lines), "全部内容");
    }

    // ---- subtitles ---------------------------------------------------------------------------------
    private void BuildSubtitleRows(IReadOnlyList<JsonElement> subtitles)
    {
        _subtitleRows.Children.Clear(); _subtitleEditors.Clear();
        foreach (var subtitle in subtitles) AddSubtitleRow(subtitle.Str("path"), subtitle.Str("lan"));
        if (subtitles.Count == 0) _subtitleRows.Children.Add(Muted("未附带字幕。"));
        UpdateSubtitleHint();
    }

    private void UpdateSubtitleHint() =>
        _subtitleHint.Text = _subtitleEditors.Count > 0 ? $"已选 {_subtitleEditors.Count} 条字幕" : string.Empty;

    private void AddSubtitleRow(string path, string lan)
    {
        if (_subtitleEditors.Count == 0) _subtitleRows.Children.Clear();
        var combo = new ComboBox { MinWidth = 140, DisplayMemberPath = "Label" };
        foreach (var (code, label) in _languages) combo.Items.Add(new ChoiceItem(code, label));
        combo.SelectedItem = combo.Items.OfType<ChoiceItem>().FirstOrDefault(c => c.Value == lan) ?? combo.Items.OfType<ChoiceItem>().FirstOrDefault();
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(combo, "字幕语言");
        var box = new TextBox { Text = path, PlaceholderText = "字幕文件（.srt）的完整路径" };
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(box, "字幕文件路径");
        var browse = new Button { Content = "浏览…" };
        var remove = new Button { Content = "移除" };
        // two lines: language and the row's buttons, then the path across the whole width (nothing sticks out of a narrow form)
        var row = new Grid { ColumnSpacing = 8, RowSpacing = 6 };
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        row.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        row.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        Grid.SetColumn(browse, 2); Grid.SetColumn(remove, 3);
        Grid.SetRow(box, 1); Grid.SetColumnSpan(box, 4);
        row.Children.Add(combo); row.Children.Add(browse); row.Children.Add(remove); row.Children.Add(box);
        var editor = (lan, box, combo);
        remove.Click += (_, _) =>
        {
            _subtitleRows.Children.Remove(row); _subtitleEditors.Remove(editor);
            if (_subtitleEditors.Count == 0) _subtitleRows.Children.Add(Muted("未附带字幕。"));
            UpdateSubtitleHint(); MarkDirty();
        };
        browse.Click += async (_, _) =>
        {
            try { var file = await HostUi.PickFileAsync(".srt"); if (file is not null) box.Text = file; }
            catch (Exception ex) { Show(_notice, $"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); }
        };
        box.TextChanged += (_, _) => { if (!_loading) MarkDirty(); };
        combo.SelectionChanged += (_, _) => { if (!_loading) MarkDirty(); };
        _subtitleEditors.Add(editor);
        _subtitleRows.Children.Add(row);
        UpdateSubtitleHint();
    }

    // ---- candidates beside their fields -----------------------------------------------------------------
    private static Grid Strip(string text, params UIElement[] actions)
    {
        var grid = new Grid { ColumnSpacing = 8 };
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        grid.Children.Add(new TextBlock { Text = text, Style = (Style)Application.Current.Resources["VrfBodyTextStyle"], TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true, VerticalAlignment = VerticalAlignment.Center });
        var buttons = Row(actions);
        Grid.SetColumn(buttons, 1);
        grid.Children.Add(buttons);
        return grid;
    }

    private void ShowSuggestion(JsonElement suggestion, bool recommending)
    {
        _catSuggest.Children.Clear(); _tagSuggest.Children.Clear(); _titleSuggest.Children.Clear(); _tagCandidates.Clear();
        _suggestRing.IsActive = recommending;
        _suggestRing.Visibility = recommending ? Visibility.Visible : Visibility.Collapsed;
        _suggestCancel.Visibility = recommending ? Visibility.Visible : Visibility.Collapsed;
        _suggestRetry.Visibility = _suggestDismiss.Visibility = Visibility.Collapsed;
        PlaceSuggestStatus(_suggestKind ?? (suggestion.ValueKind == JsonValueKind.Object ? suggestion.Strings("kinds").FirstOrDefault() : null));
        if (recommending) { _suggestText.Text = "正在请求建议…"; return; }
        if (suggestion.ValueKind != JsonValueKind.Object) { _suggestText.Text = string.Empty; _suggestKind = null; return; }
        // "state" tells why there is nothing to adopt; a host without it only sends suggestions that exist.
        var state = suggestion.Str("state", "ok");
        switch (state)
        {
            case "failed":
                _suggestText.Text = "推荐失败：" + (suggestion.Str("error").Length > 0 ? suggestion.Str("error") : "请重新请求。");
                _suggestRetry.Visibility = _suggestDismiss.Visibility = Visibility.Visible;
                return;
            case "empty":
                _suggestText.Text = "暂无合适建议。";
                _suggestDismiss.Visibility = Visibility.Visible;
                return;
            case "cancelled":
                _suggestText.Text = "推荐已取消。";
                _suggestDismiss.Visibility = Visibility.Visible;
                return;
        }
        var kinds = suggestion.Strings("kinds");
        _suggestText.Text = string.Empty;
        _suggestDismiss.Visibility = kinds.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
        if (kinds.Contains("category"))
        {
            var tid = suggestion.TryGet("tid", out var value) && value.ValueKind == JsonValueKind.Number ? (int)value.GetInt64() : 0;
            var label = suggestion.Str("tid_label");
            _catSuggest.Children.Add(tid == 0 || label.Length == 0 ? Strip("分区建议：没有合适的分区。")
                : tid == _categoryTid ? Strip($"分区建议：{label}（与当前分区相同）")
                : Strip($"分区建议：{label}", Btn("采用分区", async (_, _) => await AdoptAsync("category"))));
        }
        if (kinds.Contains("tags"))
        {
            var tags = suggestion.Strings("tags");
            var groups = suggestion.Strings("group_names");
            _tagSuggest.Children.Add(new TextBlock
            {
                Text = (tags.Count == 0 ? "标签建议：没有合适的标签。" : "标签建议：点标签加入，或全部采用。") + (groups.Count > 0 ? $"　推荐标签组：{string.Join("、", groups)}" : string.Empty),
                Style = (Style)Application.Current.Resources["VrfBodyTextStyle"], TextWrapping = TextWrapping.Wrap,
            });
            if (tags.Count > 0)
            {
                var chips = new WrapPanel { HorizontalSpacing = 6, VerticalSpacing = 6 };
                foreach (var tag in tags)
                {
                    var candidate = tag;
                    var button = new Button { Content = "＋ " + candidate, Padding = new Thickness(10, 3, 10, 3), MinHeight = 0, CornerRadius = new CornerRadius(14) };
                    Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(button, $"加入标签 {candidate}");
                    // One tag is added to the tag box like a typed one (a human edit, saved with the form); the host's own "adopt" takes them all.
                    button.Click += (_, _) => _tags.Text = SubmissionFormText.JoinTags(SubmissionFormText.ParseTags(_tags.Text).Append(candidate));
                    _tagCandidates.Add((candidate, button));
                    chips.Children.Add(button);
                }
                chips.Children.Add(Btn("全部采用", async (_, _) => await AdoptAsync("tags")));
                _tagSuggest.Children.Add(chips);
            }
        }
        if (kinds.Contains("title"))
            _titleSuggest.Children.Add(Strip("标题翻译建议：" + suggestion.Str("translated_title"), Btn("采用为翻译后标题", async (_, _) => await AdoptAsync("title"))));
        var present = SubmissionFormText.ParseTags(_tags.Text).ToHashSet(StringComparer.OrdinalIgnoreCase);
        foreach (var (tag, button) in _tagCandidates) button.IsEnabled = !present.Contains(tag);
    }

    // ---- saving ---------------------------------------------------------------------------------------
    private Dictionary<string, object?> SourceChanges()
    {
        var src = _current.Obj("source");
        var changes = new Dictionary<string, object?>();
        void Check(string key, TextBox box) { if (box.Text != src.Str(key)) changes[key] = box.Text; }
        Check("title", _sTitle); Check("url", _sUrl); Check("translated_title", _sTranslated); Check("uploader", _sUploader); Check("description", _sDesc);
        return changes;
    }

    private Dictionary<string, object?> MetaChanges()
    {
        var meta = _current.Obj("meta");
        var changes = new Dictionary<string, object?>();
        if (_title.Text != meta.Str("title")) changes["title"] = _title.Text;
        if (_desc.Text.Replace("\r\n", "\n").Replace('\r', '\n') != meta.Str("desc")) changes["desc"] = _desc.Text;
        var tags = SubmissionFormText.ParseTags(_tags.Text);
        if (!tags.SequenceEqual(meta.Strings("tags"))) changes["tags"] = tags;
        if (_source.Text != meta.Str("source")) changes["source"] = _source.Text;
        if (_cover.Text.Trim() != meta.Str("cover_path")) changes["cover_path"] = _cover.Text.Trim();
        if (_dynamic.Text != meta.Str("dynamic")) changes["dynamic"] = _dynamic.Text;
        if (_openSubtitle.IsOn != meta.Bool("open_subtitle")) changes["open_subtitle"] = _openSubtitle.IsOn;
        var copyright = _copyright.SelectedIndex == 0 ? 1 : 2;
        if (copyright != meta.Int("copyright", 2)) changes["copyright"] = copyright;
        if (_categoryTid > 0 && _categoryTid != meta.Int("tid")) changes["tid"] = _categoryTid;
        var current = _current.Items("subtitles").Select(s => (s.Str("path"), s.Str("lan"))).ToList();
        var edited = _subtitleEditors.Select(e => (e.Path.Text, (e.Language.SelectedItem as ChoiceItem)?.Value ?? string.Empty)).ToList();
        if (!current.SequenceEqual(edited)) changes["subtitles"] = edited.Select(e => new { path = e.Item1, lan = e.Item2 }).ToList();
        return changes;
    }

    /// <summary>
    /// Sends what the user changed (the one save path: the autosave, switching entries, and every command that needs the host to hold the form
    /// first). Carries the revision the form was filled from; one conflict is answered with the host's fresh revision, a second one is reported.
    /// Returns false (with the reason in the command bar) when the host did not take the edit, or when the user typed more while it was saved.
    /// </summary>
    private async Task<bool> ApplyEditsAsync(bool announce, string? expectedId = null, bool auto = false)
    {
        await _editSave.WaitAsync();
        try
        {
            if (expectedId is not null && expectedId != _currentId) return false;
            if (_currentId is null || _current.ValueKind != JsonValueKind.Object) return true;
            var id = _currentId;
            var version = _editState.EditVersion;
            var form = CaptureForm();
            var sourceChanges = SourceChanges();
            var metaChanges = MetaChanges();
            if (sourceChanges.Count == 0 && metaChanges.Count == 0)
            {
                _dirty = false;
                if (_autosave.NeedsSave) _autosave.Loaded(_loadedRevision);   // typed and typed back: nothing to save
                if (announce) Notify("submission-save", "没有需要保存的修改。", InfoBarSeverity.Informational);
                UpdateCommandBar();
                return true;
            }
            if (!_autosave.NeedsSave) _autosave.Edited();
            _autosave.Begin(version);
            UpdateCommandBar();
            JsonElement detail = default;
            string? failure = null;
            while (true)
            {
                try
                {
                    if (sourceChanges.Count > 0)
                    {
                        detail = await App.Bridge!.RequestAsync("submission.update_source", new { entry_id = id, fields = sourceChanges }, mutation: true);
                        sourceChanges = new Dictionary<string, object?>();
                    }
                    if (metaChanges.Count > 0)
                    {
                        var expected = detail.ValueKind == JsonValueKind.Object ? detail.Int("revision") : _autosave.ExpectedRevision;
                        detail = await App.Bridge!.RequestAsync("submission.update",
                            HostUi.Args(("entry_id", id), ("fields", metaChanges), ("expected_revision", expected)), mutation: true);
                    }
                    break;
                }
                catch (BridgeProtocolException ex) when (ex.Code == "revision_conflict")
                {
                    // The host raises the revision for things the user did not type (a suggestion arrived, a subtitle was found): once, take its revision.
                    long fresh;
                    try { fresh = (await App.Bridge!.RequestAsync("submission.entry", new { entry_id = id })).Int("revision"); }
                    catch (Exception inner) { failure = HostUi.Describe(inner); break; }
                    detail = default;
                    if (_autosave.RetryAfterConflict(fresh)) continue;
                    _autosave.Conflicted("稿件已在别处修改。请从“更多”重新载入稿件（会放弃未保存的输入）。");
                    failure = _autosave.Error;
                    break;
                }
                catch (Exception ex) { failure = HostUi.Describe(ex); break; }
            }
            if (failure is not null)
            {
                if (!_autosave.IsProblem) _autosave.Failed(failure);
                if (!auto) Show(_notice, $"保存修改失败：{failure}", InfoBarSeverity.Error);
                UpdateCommandBar();
                return false;
            }
            if (_currentId != id) return false;
            var saved = _autosave.Succeeded(_editState.EditVersion, detail.Int("revision"));
            ApplyEcho(detail.Clone(), form);
            if (saved) _dirty = false;
            if (announce) Notify("submission-save", "修改已保存。", InfoBarSeverity.Success);
            if (_autosave.State == AutosaveState.Pending) ScheduleAutosave();
            UpdateCommandBar();
            return saved;
        }
        finally { _editSave.Release(); }
    }

    private async Task ReapplyAsync(string field)
    {
        if (_currentId is null) return;
        if (!await ApplyEditsAsync(false)) return;
        var id = _currentId; var version = _editState.EditVersion; var form = CaptureForm();
        await Guard(async () => ApplyReplyIfUnchanged(id, version, form, await App.Bridge!.RequestAsync("submission.reapply", new { entry_id = id, fields = new[] { field } }, mutation: true)));
    }

    private async Task ApplyTagGroupAsync()
    {
        if (_currentId is null || _tagGroup.SelectedItem is not ChoiceItem group) { Show(_notice, "请先选择一个标签组。", InfoBarSeverity.Warning); return; }
        if (!await ApplyEditsAsync(false)) return;
        var id = _currentId; var version = _editState.EditVersion; var form = CaptureForm();
        await Guard(async () => ApplyReplyIfUnchanged(id, version, form, await App.Bridge!.RequestAsync("submission.apply_tag_group", new { entry_id = id, group_index = int.Parse(group.Value) }, mutation: true)));
    }

    private void ApplyReplyIfUnchanged(string? id, long version, FormSnapshot form, JsonElement detail)
    {
        if (id != _currentId) return;
        if (_editState.CanApply(id, _currentId, version) && !_dirty) FillForm(detail.Clone());
        else FillPreservingLaterEdits(detail, form);
    }

    private async Task ValidateAsync()
    {
        if (_currentId is null || !await ApplyEditsAsync(false)) return;
        await Guard(async () =>
        {
            var result = await App.Bridge!.RequestAsync("submission.validate", new { entry_id = _currentId, check_files = true });
            ShowValidation(result);
            Notify("submission-validate", result.Bool("valid") ? "校验通过（含文件检查）。" : "校验未通过，问题已标在对应字段旁。",
                result.Bool("valid") ? InfoBarSeverity.Success : InfoBarSeverity.Warning);
        });
    }

    private async Task SaveDraftAsync()
    {
        if (_currentId is null || !await ApplyEditsAsync(false)) return;
        await Guard(async () =>
        {
            var reply = await App.Bridge!.RequestAsync("submission.save_draft", new { entry_id = _currentId }, mutation: true);
            ApplyState(reply.Obj("state"));
            Notify("submission-draft", "草稿已保存（与 Qt 前端共用）。", InfoBarSeverity.Success);
        });
    }

    private async Task SubmitAsync()
    {
        if (_currentId is null || _submitBusy) return;
        _submitBusy = true;
        UpdateCommandBar();
        try
        {
            if (!await ApplyEditsAsync(false)) return;
            var id = _currentId;
            await Guard(async () =>
            {
                var result = await HostUi.RequestWithDecisionsAsync(XamlRoot, "submission.submit",
                    decision => HostUi.Args(("entry_id", id), ("decision_id", decision)), mutation: true, timeout: TimeSpan.FromSeconds(30));
                if (result is null) { Notify("submission-queued", "已取消，未加入投稿队列。", InfoBarSeverity.Informational); return; }
                if (result.Value.Str("status") == "invalid")
                {
                    ShowValidation(result.Value.Obj("validation"));
                    Show(_notice, result.Value.Str("message"), InfoBarSeverity.Warning);
                    FocusNextIssue();
                    return;
                }
                ApplyState(result.Value.Obj("state"));
                // Keep editing visible; the notice can switch the right area to the queue when it is in tab mode.
                var hidden = !SubmissionLayout.QueueDocked(_mode);
                Notify("submission-queued", "已加入投稿队列。上传期间请不要关闭程序；关闭会取消上传。", InfoBarSeverity.Success,
                    hidden ? "查看队列" : null, hidden ? () => ShowWorkspaceView(true) : null);
            }, "投稿未加入队列");
        }
        finally { _submitBusy = false; UpdateCommandBar(); }
    }

    private void SetRecommendEnabled(bool enabled) => _recCategory.IsEnabled = _recTags.IsEnabled = _recTitle.IsEnabled = enabled;

    /// <summary>The one request status (ring, text, cancel/retry/dismiss) sits beside the button of the field that was asked about.</summary>
    private void PlaceSuggestStatus(string? kind)
    {
        var slot = _suggestSlots[kind is not null && _suggestSlots.ContainsKey(kind) ? kind : "category"];
        ChildPlacement.Move<UIElement>(_suggestStatus, slot.Children,
            _suggestSlots.Values.Select(owner => (ICollection<UIElement>)owner.Children));
    }

    private async Task RecommendAsync(string? kind = null)
    {
        if (_currentId is null || !await ApplyEditsAsync(false)) return;
        // Retry asks again for what the last request asked for.
        kind ??= _suggestKind ?? "category";
        _suggestKind = kind;
        var kinds = new[] { kind };
        var id = _currentId; var version = _editState.EditVersion; var form = CaptureForm();
        await Guard(async () =>
        {
            var reply = await App.Bridge!.RequestAsync("submission.recommend", new { entry_id = id, kinds }, mutation: true, timeout: TimeSpan.FromSeconds(30));
            ApplyReplyIfUnchanged(id, version, form, reply.Obj("entry"));
        }, "无法请求建议");
    }

    private async Task AdoptAsync(string kind)
    {
        if (_currentId is null || !await ApplyEditsAsync(false)) return;
        var id = _currentId; var version = _editState.EditVersion; var form = CaptureForm();
        await Guard(async () => ApplyReplyIfUnchanged(id, version, form, await App.Bridge!.RequestAsync("submission.adopt", new { entry_id = id, kind }, mutation: true)));
    }

    /// <summary>Drops the candidates; while a request runs it also cancels the request (the host keeps a "cancelled" mark).</summary>
    private async Task DismissAsync()
    {
        if (_currentId is null || !await ApplyEditsAsync(false)) return;
        var id = _currentId; var version = _editState.EditVersion; var form = CaptureForm();
        await Guard(async () => ApplyReplyIfUnchanged(id, version, form, await App.Bridge!.RequestAsync("submission.dismiss_suggestion", new { entry_id = id }, mutation: true)));
    }
}
