using System.Collections.ObjectModel;
using System.Text.Json;
using Microsoft.UI.Xaml;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.ViewModels;

/// <summary>One entry (a video being prepared) in the left pane.</summary>
public sealed class SubmissionEntryItem : ObservableBase
{
    private string _title = string.Empty;
    private string _subline = string.Empty;
    private string _statusText = string.Empty;
    private SubmissionEntryText.Status _status;

    public string Id { get; private set; } = string.Empty;
    public string Title { get => _title; private set => Set(ref _title, value); }
    public string Subline { get => _subline; private set { if (Set(ref _subline, value)) Raise(nameof(ShowSubline)); } }
    public bool ShowSubline => _subline.Length > 0;
    public string StatusText { get => _statusText; private set { if (Set(ref _statusText, value)) Raise(nameof(ShowStatus)); } }
    public bool ShowStatus => _statusText.Length > 0;
    public bool IsBusy => _status == SubmissionEntryText.Status.Busy;
    public bool IsWarning => _status == SubmissionEntryText.Status.Warning;
    public bool IsPlainStatus => _status is SubmissionEntryText.Status.Info or SubmissionEntryText.Status.Busy;
    public string AutomationName => StatusText.Length > 0 ? $"{Title}，{StatusText}" : Title;

    public static SubmissionEntryItem From(JsonElement row)
    {
        var item = new SubmissionEntryItem();
        item.Update(row);
        return item;
    }

    public void Update(JsonElement row)
    {
        Id = row.Str("entry_id", Id);
        var videoName = row.Str("video_name");
        Title = SubmissionEntryText.Title(row.Str("title"), videoName);
        Subline = SubmissionEntryText.Subline(row.Str("title"), videoName);
        var (kind, text) = SubmissionEntryText.StatusOf(row.Bool("valid", true), (int)row.Int("issue_count"), row.Bool("recommending"), row.Bool("has_suggestion"));
        _status = kind;
        Raise(nameof(IsBusy)); Raise(nameof(IsWarning)); Raise(nameof(IsPlainStatus));
        StatusText = text;
        Raise(nameof(AutomationName));
    }
}

/// <summary>A saved draft in the queue pane.</summary>
public sealed class SubmissionDraftItem : ObservableBase
{
    private string _title = string.Empty;
    private string _subline = string.Empty;

    public string Id { get; private set; } = string.Empty;
    public string Title { get => _title; private set => Set(ref _title, value); }
    public string Subline { get => _subline; private set => Set(ref _subline, value); }
    public string AutomationName => $"草稿：{Title}，{Subline}";

    public static SubmissionDraftItem From(JsonElement row)
    {
        var item = new SubmissionDraftItem();
        item.Update(row);
        return item;
    }

    public void Update(JsonElement row)
    {
        Id = row.Str("draft_id", Id);
        var title = row.Str("title");
        var videoName = row.Str("video_name");
        Title = title.Trim().Length > 0 ? title : videoName;
        var saved = SubmissionTaskText.SavedAt(row.TryGet("updated_at", out var stamp) ? StampText(stamp) : string.Empty);
        Subline = string.Join(" · ", new[] { title.Trim().Length > 0 ? videoName : string.Empty, saved }.Where(part => part.Length > 0));
        Raise(nameof(AutomationName));
    }

    private static string StampText(JsonElement stamp) => stamp.ValueKind switch
    {
        JsonValueKind.String => stamp.GetString() ?? string.Empty,
        JsonValueKind.Number => stamp.GetDouble().ToString(System.Globalization.CultureInfo.InvariantCulture),
        _ => string.Empty,
    };
}

/// <summary>
/// One upload task of the host's queue: title and badge, the one inline action, the overflow menu, a bar while it runs, and the lines
/// that tell the user what is happening. A task whose result is unknown ("待核对") has its own badge and its own explanation line
/// in the warning style, apart from a failure's reason in the danger style, so the two are never mistaken for each other.
/// </summary>
public sealed class SubmissionTaskItem : ObservableBase
{
    private string _title = string.Empty;
    private string _subline = string.Empty;
    private string _badgeText = string.Empty;
    private BadgeKind _badgeKind;
    private SubmissionSubtitleStatus _subtitleStatus = new(string.Empty, BadgeKind.Neutral);
    private double _percent;
    private bool _showProgress;
    private bool _indeterminate;
    private string _progressLine = string.Empty;
    private string _failureText = string.Empty;
    private string _checkText = string.Empty;
    private TaskAction _primary;
    private bool _hasMenu;

    public string Id { get; private set; } = string.Empty;
    public string State { get; private set; } = string.Empty;
    public bool NeedsCheck { get; private set; }
    public bool CanCancel { get; private set; }
    public bool CanResubmit { get; private set; }
    public bool CanRemove { get; private set; }
    public bool HasResume { get; private set; }
    public string ArchiveUrl { get; private set; } = string.Empty;
    /// <summary>The address of the video that may already exist (a task whose result is unknown); https only.</summary>
    public string SuspectedUrl { get; private set; } = string.Empty;
    public bool LoadBackSupported { get; private set; }
    public IReadOnlyList<TaskAction> MenuActions { get; private set; } = Array.Empty<TaskAction>();
    private string _detailsText = string.Empty;

    public string Title { get => _title; private set => Set(ref _title, value); }
    public string Subline { get => _subline; private set { if (Set(ref _subline, value)) Raise(nameof(ShowSubline)); } }
    public bool ShowSubline => _subline.Length > 0;
    public string BadgeText { get => _badgeText; private set => Set(ref _badgeText, value); }
    public BadgeKind BadgeKind { get => _badgeKind; private set => Set(ref _badgeKind, value); }
    public SubmissionSubtitleStatus SubtitleStatus
    {
        get => _subtitleStatus;
        private set { if (Set(ref _subtitleStatus, value)) Raise(nameof(ShowSubtitleStatus)); }
    }
    public bool ShowSubtitleStatus => _subtitleStatus.Text.Length > 0;
    public double Percent { get => _percent; private set => Set(ref _percent, value); }
    public bool ShowProgress { get => _showProgress; private set => Set(ref _showProgress, value); }
    public bool Indeterminate { get => _indeterminate; private set => Set(ref _indeterminate, value); }
    public string ProgressLine { get => _progressLine; private set { if (Set(ref _progressLine, value)) Raise(nameof(ShowProgressLine)); } }
    public bool ShowProgressLine => _progressLine.Length > 0;
    public string FailureText { get => _failureText; private set { if (Set(ref _failureText, value)) Raise(nameof(ShowFailure)); } }
    public bool ShowFailure => _failureText.Length > 0;
    public string CheckText { get => _checkText; private set { if (Set(ref _checkText, value)) Raise(nameof(ShowCheck)); } }
    public bool ShowCheck => _checkText.Length > 0;
    public TaskAction Primary { get => _primary; private set { if (Set(ref _primary, value)) { Raise(nameof(HasPrimary)); Raise(nameof(PrimaryText)); Raise(nameof(PrimaryGlyph)); } } }
    public bool HasPrimary => _primary != TaskAction.None;
    public string PrimaryText => SubmissionTaskText.ActionText(_primary);
    public string PrimaryGlyph => IconMap.Glyph(SubmissionTaskText.ActionIcon(_primary));
    public bool HasMenu { get => _hasMenu; private set => Set(ref _hasMenu, value); }
    public string DetailsText => _detailsText;
    public string AutomationName => $"{Title}，状态：{BadgeText}" + (ShowSubtitleStatus ? $"，{SubtitleStatus.Text}" : string.Empty);

    /// <summary>The page hooks these when it adds the row; the row's buttons call them (a template cannot name a page handler).</summary>
    public Action<SubmissionTaskItem, TaskAction>? ActionRequested { get; set; }
    public Action<SubmissionTaskItem, FrameworkElement>? MenuRequested { get; set; }
    public void RunPrimary(object sender, RoutedEventArgs e) => ActionRequested?.Invoke(this, _primary);
    public void OpenMenu(object sender, RoutedEventArgs e) { if (sender is FrameworkElement anchor) MenuRequested?.Invoke(this, anchor); }

    public static SubmissionTaskItem From(JsonElement task, bool loadBackSupported)
    {
        var item = new SubmissionTaskItem();
        item.Update(task, loadBackSupported);
        return item;
    }

    private static double? Number(JsonElement task, string name) =>
        task.TryGet(name, out var value) && value.ValueKind == JsonValueKind.Number ? value.GetDouble() : null;

    private static long? Whole(JsonElement task, string name) => Number(task, name) is double value && double.IsFinite(value) ? (long)value : null;

    public void Update(JsonElement task, bool loadBackSupported)
    {
        Id = task.Str("task_id", Id);
        State = task.Str("state", State);
        NeedsCheck = task.Bool("needs_check");
        CanCancel = task.Bool("can_cancel");
        CanResubmit = task.Bool("can_resubmit");
        CanRemove = task.Bool("can_remove");
        HasResume = task.Bool("has_resume");
        LoadBackSupported = loadBackSupported;
        var archive = task.Str("archive_url");
        ArchiveUrl = SubmissionTaskText.IsSafeArchiveUrl(archive) ? archive : string.Empty;
        var suspected = task.Str("suspected_archive_url");
        SuspectedUrl = SubmissionTaskText.IsSafeArchiveUrl(suspected) ? suspected : string.Empty;
        // "can_edit" comes with the host command that loads a task back; without the field the command's presence decides.
        loadBackSupported = loadBackSupported && task.Bool("can_edit", true);

        Title = task.Str("title");
        var fileName = task.Str("filename", task.Str("video_name"));
        Subline = SubmissionTaskText.Subline((int)task.Int("copyright"), task.Str("tid_label"), fileName);
        BadgeKind = StateMap.ForSubmission(State, NeedsCheck);
        SubtitleStatus = SubmissionSubtitleStatus.From(task);
        var percent = Number(task, "percent");
        var stateLabel = task.Str("state_label", State);
        BadgeText = SubmissionTaskText.BadgeText(stateLabel, State, percent);

        var running = State == "running";
        var shown = SubmissionTaskText.Percent(percent, running && (task.Bool("indeterminate") || percent is null));
        ShowProgress = running;
        Indeterminate = running && shown is null;
        Percent = shown ?? 0;
        var stage = SubmissionTaskText.StageLine(task.Str("phase_label"), running ? percent : null, (int)task.Int("phase_index"), (int)task.Int("phase_count"));
        ProgressLine = running
            ? SubmissionTaskText.ProgressLine(stage, SubmissionTaskText.ByteLine(Whole(task, "uploaded_bytes"), Whole(task, "total_bytes")),
                SubmissionTaskText.FormatSpeed(Number(task, "speed_bps")), SubmissionTaskText.FormatEta(Number(task, "eta_seconds")))
            : State == "queued" ? "等待上传" : string.Empty;

        var error = task.Str("error");
        var hint = task.Str("published_hint");
        if (NeedsCheck && State == "failed")
        {
            CheckText = hint.Length > 0 ? hint : "结果未知：B 站可能已经收到这个稿件。请先到创作中心核对，确认没有后再重新投稿。";
            FailureText = error;
        }
        else
        {
            CheckText = string.Empty;
            FailureText = State is "failed" or "cancelled" ? error : string.Empty;
        }

        Primary = SubmissionTaskText.Primary(State, NeedsCheck, CanCancel, CanResubmit, ArchiveUrl.Length > 0, loadBackSupported);
        MenuActions = SubmissionTaskText.Menu(State, NeedsCheck, CanResubmit, CanRemove, ArchiveUrl.Length > 0, loadBackSupported, _primary, SuspectedUrl.Length > 0);
        HasMenu = MenuActions.Count > 0;

        var lines = new List<string> { $"{Title}（{stateLabel}）" };
        if (fileName.Length > 0) lines.Add($"视频：{fileName}");
        if (task.Str("bvid").Length > 0) lines.Add($"BV 号：{task.Str("bvid")}");
        if (hint.Length > 0) lines.Add(hint);
        if (error.Length > 0) lines.Add(error);
        if (ShowSubtitleStatus) lines.Add(SubtitleStatus.Text);
        lines.AddRange(task.Strings("warnings"));
        if (HasResume) lines.Add("视频已传到 B 站：重新确认时无需重传，只重新提交。");
        _detailsText = string.Join("\n", lines);
        Raise(nameof(DetailsText));
        Raise(nameof(AutomationName));
    }
}

/// <summary>Keeps an observable list in step with a snapshot: rows are matched by id, updated in place and reordered, so selection and scroll position survive.</summary>
internal static class ItemSync
{
    public static void Apply<TItem>(ObservableCollection<TItem> target, IReadOnlyList<JsonElement> rows, Func<JsonElement, string> rowId,
        Func<TItem, string> itemId, Func<JsonElement, TItem> create, Action<TItem, JsonElement> update)
    {
        var wanted = rows.Select(rowId).ToList();
        for (var i = target.Count - 1; i >= 0; i--)
            if (!wanted.Contains(itemId(target[i]))) target.RemoveAt(i);
        for (var index = 0; index < rows.Count; index++)
        {
            var existing = -1;
            for (var i = index; i < target.Count; i++) if (itemId(target[i]) == wanted[index]) { existing = i; break; }
            if (existing < 0) target.Insert(index, create(rows[index]));
            else
            {
                if (existing != index) target.Move(existing, index);
                update(target[index], rows[index]);
            }
        }
    }
}
