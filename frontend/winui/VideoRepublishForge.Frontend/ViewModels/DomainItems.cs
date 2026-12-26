using System.Text.Json;
using Microsoft.UI.Xaml;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.ViewModels;

/// <summary>A value/label pair for ComboBoxes; <see cref="ToString"/> is the visible text.</summary>
public sealed record ChoiceItem(string Value, string Label)
{
    public override string ToString() => Label;

    public static IReadOnlyList<ChoiceItem> From(IEnumerable<string> values, Func<string, string>? label = null) =>
        values.Select(value => new ChoiceItem(value, label?.Invoke(value) ?? value)).ToList();
}

/// <summary>
/// One queued speech item as the host describes it (the host owns every state). What a row shows is worked out by
/// <see cref="SpeechRows"/> (pure logic with tests); this class only holds the values the row binds to.
/// </summary>
public sealed class SpeechQueueItem : ObservableBase
{
    private string _badgeText = string.Empty;
    private BadgeKind _badgeKind;
    private string _subline = string.Empty;
    private string _failure = string.Empty;
    private string _fullText = string.Empty;
    private double _progress;
    private bool _showProgress;
    private bool _indeterminate;
    private bool _showComponents;

    public string Id { get; private set; } = string.Empty;
    public string Path { get; private set; } = string.Empty;
    public string Name { get; private set; } = string.Empty;
    public string Kind { get; private set; } = "transcribe";
    public string State { get; private set; } = "waiting";
    public string StateLabel { get; private set; } = string.Empty;
    public string OutputPath { get; private set; } = string.Empty;
    public string Detail { get; private set; } = string.Empty;
    public bool CanImport { get; private set; }
    public bool CanRetryTiming { get; private set; }
    public bool Active => SpeechRows.IsActive(State);

    /// <summary>The state in words (with the percentage while it runs): the text of the row's badge.</summary>
    public string BadgeText { get => _badgeText; private set => Set(ref _badgeText, value); }
    public BadgeKind BadgeKind { get => _badgeKind; private set => Set(ref _badgeKind, value); }
    public string Subline { get => _subline; private set => Set(ref _subline, value); }
    public bool ShowSubline => _subline.Length > 0;

    /// <summary>Why a failed item failed, in full; empty otherwise.</summary>
    public string FailureReason { get => _failure; private set { if (Set(ref _failure, value)) Raise(nameof(ShowFailure)); } }
    public bool ShowFailure => _failure.Length > 0;

    /// <summary>True when the failure is a missing component, model or runtime and the component page installs it.</summary>
    public bool ShowComponents { get => _showComponents; private set => Set(ref _showComponents, value); }

    public double Progress { get => _progress; private set => Set(ref _progress, value); }
    public bool ShowProgress { get => _showProgress; private set => Set(ref _showProgress, value); }
    public bool Indeterminate { get => _indeterminate; private set => Set(ref _indeterminate, value); }

    /// <summary>Everything about the row, nothing shortened (tool tip).</summary>
    public string FullText { get => _fullText; private set => Set(ref _fullText, value); }
    public string AutomationName => $"{Name}，状态：{StateLabel}" + (ShowFailure ? $"，{FailureReason}" : string.Empty);

    /// <summary>The row's "前往组件页" button (bound with x:Bind: a template cannot name a page handler).</summary>
    public void OpenComponents(object sender, RoutedEventArgs e) => App.MainWindow?.NavigateTo("components");

    public static SpeechQueueItem From(JsonElement item)
    {
        var result = new SpeechQueueItem();
        result.Update(item);
        return result;
    }

    public void Update(JsonElement item)
    {
        Id = item.Str("item_id", Id);
        Path = item.Str("path", Path);
        Name = item.Str("name", Name);
        Kind = item.Str("kind", Kind);
        State = item.Str("state", State);
        OutputPath = item.Str("output_path");
        CanImport = item.Bool("can_import");
        CanRetryTiming = item.Bool("can_retry_timing");
        StateLabel = item.Str("state_label", State);
        var hasProgress = item.TryGet("progress", out var progress) && progress.ValueKind == JsonValueKind.Number;
        var percent = hasProgress ? progress.GetInt32() : (int?)null;
        Detail = item.Str("detail");
        var stage = item.Str("stage_label");
        var warning = item.Str("warning");
        var handoff = item.Str("handoff");
        var watched = item.Bool("watched");
        BadgeKind = StateMap.ForSpeech(State);
        BadgeText = SpeechRows.BadgeText(StateLabel, State, percent);
        Subline = SpeechRows.Subline(Kind, State, stage, Detail, item.Str("text_label"), warning, handoff, Path, OutputPath, watched);
        FailureReason = SpeechRows.FailureReason(State, Detail);
        ShowComponents = SpeechRows.ShowComponentsAction(State, item.Str("action"), item.Str("error_code"));
        Progress = percent ?? 0;
        ShowProgress = SpeechRows.ShowProgress(State);
        Indeterminate = SpeechRows.Indeterminate(State, hasProgress);
        FullText = SpeechRows.FullText(Name, Path, StateLabel, stage, State == "failed" ? string.Empty : Detail, warning, handoff, OutputPath);
        Raise(nameof(Name));
        Raise(nameof(Active));
        Raise(nameof(ShowSubline));
        Raise(nameof(AutomationName));
    }
}

/// <summary>One preflight check of the speech page: a word, a glyph and a colour for its severity, the title and the reason.</summary>
public sealed class PreflightRowItem
{
    public PreflightRowItem(string id, string title, string message, PreflightSeverity severity, bool showComponents)
    {
        Id = id;
        Title = title;
        Message = message;
        Severity = severity;
        ShowComponents = showComponents;
    }

    public string Id { get; }
    public string Title { get; }
    public string Message { get; }
    public PreflightSeverity Severity { get; }
    public bool ShowComponents { get; }
    public BadgeKind BadgeKind => SpeechRows.PreflightBadge(Severity);
    public string Label => SpeechRows.PreflightLabel(Severity);
    public string AutomationName => $"{Title}，{Label}：{Message}";
    public void OpenComponents(object sender, RoutedEventArgs e) => App.MainWindow?.NavigateTo("components");

    public static IReadOnlyList<PreflightRowItem> From(IEnumerable<JsonElement> checks) =>
        checks.Select(check =>
        {
            var severity = SpeechRows.Severity(check.Str("severity"), check.Bool("ok", true));
            return new PreflightRowItem(check.Str("id"), check.Str("title"), check.Str("message"), severity,
                severity == PreflightSeverity.Error && check.Str("action") == "components");
        }).OrderBy(row => row.Severity).ToList();   // OrderBy is stable: the host's order stays inside a group
}

/// <summary>A download an earlier session left behind: its title and size, its link, and the button that puts the link back into the parse box.</summary>
public sealed class PartialEntry
{
    private readonly Action<string> _fill;

    public PartialEntry(string title, string url, Action<string> fill)
    {
        Title = title;
        Url = url;
        _fill = fill;
    }

    public string Title { get; }
    public string Url { get; }
    public void Fill(object sender, RoutedEventArgs e) => _fill(Url);
}

/// <summary>One parsed (or parsing) URL.</summary>
public sealed class OnlineResultItem : ObservableBase
{
    private string _title = string.Empty;
    private string _detail = string.Empty;
    private string _badgeText = string.Empty;
    private BadgeKind _badgeKind;

    public string Id { get; private set; } = string.Empty;
    public string State { get; private set; } = string.Empty;
    public bool Success => State == "success";
    public bool Failed => State == "failed";
    public string Url { get; private set; } = string.Empty;
    public string Error { get; private set; } = string.Empty;
    public string ErrorKind { get; private set; } = string.Empty;
    public IReadOnlyList<string> RecoveryActions { get; private set; } = Array.Empty<string>();
    public string Title { get => _title; private set => Set(ref _title, value); }
    public string Detail { get => _detail; private set => Set(ref _detail, value); }
    public string BadgeText { get => _badgeText; private set => Set(ref _badgeText, value); }
    public BadgeKind BadgeKind { get => _badgeKind; private set => Set(ref _badgeKind, value); }
    public string AutomationName => $"{Title}，状态：{BadgeText}";

    public static OnlineResultItem From(JsonElement item)
    {
        var result = new OnlineResultItem();
        result.Update(item);
        return result;
    }

    public void Update(JsonElement item)
    {
        Id = item.Str("result_id", Id);
        State = item.Str("state", State);
        Url = item.Str("url", Url);
        Error = item.Str("error");
        ErrorKind = item.Str("error_kind");
        RecoveryActions = item.Strings("recovery_actions").Where(OnlineRows.IsKnownRecovery).ToList();
        var title = item.Str("title");
        Title = title.Length > 0 ? title : Url;
        (BadgeText, BadgeKind) = State switch
        {
            "waiting" => ("等待解析", BadgeKind.Neutral),
            "parsing" => ("解析中", BadgeKind.Running),
            "cancelled" => ("已取消", BadgeKind.Neutral),
            "failed" => ("解析失败", BadgeKind.Failed),
            _ => ("可下载", BadgeKind.Completed),
        };
        Detail = State switch
        {
            "waiting" or "parsing" or "cancelled" => string.Empty,
            "failed" => Error,
            _ => string.Join(" · ", new[] { item.Str("uploader"), item.Str("duration") }.Where(text => text.Length > 0)),
        };
        Raise(nameof(State));
        Raise(nameof(Success));
        Raise(nameof(Failed));
        Raise(nameof(AutomationName));
    }
}

/// <summary>One download task in the host's queue.</summary>
public sealed class OnlineTaskItem : ObservableBase
{
    private string _title = string.Empty;
    private string _badgeText = string.Empty;
    private BadgeKind _badgeKind;
    private string _quality = string.Empty;
    private string _speedLine = string.Empty;
    private string _detail = string.Empty;
    private double _percent;
    private bool _showProgress;
    private bool _indeterminate;
    private bool _progressPaused;
    private bool _progressError;
    private RowAction _primary;

    public string Id { get; private set; } = string.Empty;
    public string State { get; private set; } = string.Empty;
    public string OutputPath { get; private set; } = string.Empty;
    public string SubtitlePath { get; private set; } = string.Empty;
    public string OutputDir { get; private set; } = string.Empty;
    public bool CanPause { get; private set; }
    public bool CanResume { get; private set; }
    public bool CanSuspend { get; private set; }
    public bool CanCancel { get; private set; }
    public bool CanRetry { get; private set; }
    public bool CanRemove { get; private set; }
    public bool CanImportSubtitle { get; private set; }
    public bool CanQueueMedia { get; private set; }
    public bool UsesCookies { get; private set; } = true;
    public IReadOnlyList<string> RecoveryActions { get; private set; } = Array.Empty<string>();

    public string Title { get => _title; private set => Set(ref _title, value); }
    public string BadgeText { get => _badgeText; private set => Set(ref _badgeText, value); }
    public BadgeKind BadgeKind { get => _badgeKind; private set => Set(ref _badgeKind, value); }

    /// <summary>The quality tag of the task ("1080p mp4 + 字幕 en").</summary>
    public string Quality { get => _quality; private set { if (Set(ref _quality, value)) Raise(nameof(ShowQuality)); } }
    public bool ShowQuality => _quality.Length > 0;

    /// <summary>Speed and time left (or the host's summary): a line of its own, in body size, because it is what a user watches.</summary>
    public string SpeedLine { get => _speedLine; private set { if (Set(ref _speedLine, value)) Raise(nameof(ShowSpeedLine)); } }
    public bool ShowSpeedLine => _speedLine.Length > 0;

    public string Detail { get => _detail; private set { if (Set(ref _detail, value)) Raise(nameof(ShowDetail)); } }
    public bool ShowDetail => _detail.Length > 0;
    public double Percent { get => _percent; private set => Set(ref _percent, value); }
    public bool ShowProgress { get => _showProgress; private set => Set(ref _showProgress, value); }
    public bool Indeterminate { get => _indeterminate; private set => Set(ref _indeterminate, value); }
    public bool ProgressPaused { get => _progressPaused; private set => Set(ref _progressPaused, value); }
    public bool ProgressError { get => _progressError; private set => Set(ref _progressError, value); }

    /// <summary>The inline action of the row (pause, continue or retry) and its words and glyph.</summary>
    public RowAction Primary { get => _primary; private set { if (Set(ref _primary, value)) { Raise(nameof(HasPrimary)); Raise(nameof(PrimaryText)); Raise(nameof(PrimaryGlyph)); } } }
    public bool HasPrimary => _primary != RowAction.None;
    public string PrimaryText => OnlineRows.PrimaryText(_primary);
    public string PrimaryGlyph => IconMap.Glyph(OnlineRows.PrimaryIcon(_primary));
    public string AutomationName => $"{Title}，状态：{BadgeText}";

    /// <summary>The page hooks these when it adds the row; the row's buttons call them (a template cannot name a page handler).</summary>
    public Action<OnlineTaskItem>? PrimaryRequested { get; set; }
    public Action<OnlineTaskItem, FrameworkElement>? MenuRequested { get; set; }
    public void RunPrimary(object sender, RoutedEventArgs e) => PrimaryRequested?.Invoke(this);
    public void OpenMenu(object sender, RoutedEventArgs e) { if (sender is FrameworkElement anchor) MenuRequested?.Invoke(this, anchor); }

    public static OnlineTaskItem From(JsonElement item)
    {
        var result = new OnlineTaskItem();
        result.Update(item);
        return result;
    }

    public void Update(JsonElement item)
    {
        Id = item.Str("task_id", Id);
        State = item.Str("state", State);
        OutputPath = item.Str("output_path");
        SubtitlePath = item.Str("subtitle_path");
        OutputDir = item.Str("output_dir");
        CanPause = item.Bool("can_pause");
        CanResume = item.Bool("can_resume");
        CanSuspend = item.Bool("can_suspend");
        CanCancel = item.Bool("can_cancel");
        CanRetry = item.Bool("can_retry");
        CanRemove = item.Bool("can_remove");
        CanImportSubtitle = item.Bool("can_import_subtitle");
        CanQueueMedia = item.Bool("can_queue_media");
        UsesCookies = item.Bool("use_cookies", true);
        RecoveryActions = item.Strings("recovery_actions").Where(OnlineRows.IsKnownRecovery).ToList();
        Title = item.Str("title", Title);
        BadgeKind = StateMap.ForOnline(State);
        BadgeText = item.Str("state_label", State);
        Quality = item.Str("badge");
        var hasPercent = item.TryGet("percent", out var percent) && percent.ValueKind == JsonValueKind.Number;
        Percent = hasPercent ? Math.Clamp(percent.GetDouble(), 0, 100) : 0;
        Indeterminate = State == "running" && !hasPercent;
        ShowProgress = OnlineRows.ShowProgress(State, hasPercent && Percent > 0);
        ProgressPaused = OnlineRows.ProgressPaused(State);
        ProgressError = OnlineRows.ProgressError(State);
        var summary = item.Str("summary");
        SpeedLine = State is "running" or "paused" ? OnlineRows.SpeedLine(item.Str("speed"), item.Str("eta"), summary) : string.Empty;
        Detail = OnlineRows.Detail(State, State is "running" or "paused" ? string.Empty : summary, item.Str("error"), item.Str("note"),
            item.Str("resumable"), item.Bool("needs_reparse"));
        Primary = OnlineRows.Primary(CanPause, CanResume, CanRetry);
        Raise(nameof(AutomationName));
    }
}
