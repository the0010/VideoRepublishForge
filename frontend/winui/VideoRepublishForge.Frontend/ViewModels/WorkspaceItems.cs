using System.Text.Json;
using Microsoft.UI.Xaml;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.ViewModels;

/// <summary>One open subtitle file as the host describes it (host is authoritative).</summary>
public sealed class WorkspaceDocument : ObservableBase
{
    private string _title = string.Empty;
    private string _display = string.Empty;
    private string _detail = string.Empty;
    private string? _taskStatus;
    private bool _isChecked;

    public string Id { get; private set; } = string.Empty;
    public string Path { get; private set; } = string.Empty;
    public long Revision { get; private set; }
    public int RowCount { get; private set; }
    public int TranslatedCount { get; private set; }
    public int UntranslatedCount { get; private set; }
    public int DiagnosticCount { get; private set; }
    public bool CanUndo { get; private set; }
    public bool CanRedo { get; private set; }
    public bool Running { get; private set; }
    public string Error { get; private set; } = string.Empty;
    /// <summary>ok / changed / missing: whether the source SRT still matches the saved work document (T14).</summary>
    public string SourceState { get; private set; } = "ok";
    /// <summary>pending / linked / ambiguous / not_found / incomplete / error: subtitle to video link (T15).</summary>
    public string VideoState { get; private set; } = string.Empty;
    public string VideoPath { get; private set; } = string.Empty;
    public IReadOnlyList<string> VideoCandidates { get; private set; } = Array.Empty<string>();
    public bool Paused { get; private set; }

    /// <summary>The status of this file inside the current or last translation task (waiting / running / paused / error ...), or null.</summary>
    public string? TaskStatus { get => _taskStatus; set { if (Set(ref _taskStatus, value)) RaiseState(); } }

    internal DocumentState State => DocumentLabels.State(new DocumentFacts(Running, SourceState, Error.Length > 0, TranslatedCount, UntranslatedCount, TaskStatus));

    /// <summary>Coarse state used by the file list filter: new, waiting, running, paused, partial, done, attention.</summary>
    public string StatusKey => State.Key;
    public string StateLabel => State.Label;
    public BadgeKind StateKind => State.Kind;
    public double ProgressPercent => RowCount <= 0 ? 0 : Math.Min(100, TranslatedCount * 100.0 / RowCount);
    public bool ShowProgress => StatusKey is "running" or "partial" or "paused" && RowCount > 0;

    /// <summary>The host's file name (search and tool tips use it).</summary>
    public string Title { get => _title; private set { if (Set(ref _title, value)) Raise(nameof(CheckName)); } }

    /// <summary>The name shown in the list: <see cref="Title"/>, with the folder added when another open file has the same name.</summary>
    public string Display { get => _display.Length > 0 ? _display : _title; set { if (Set(ref _display, value)) Raise(nameof(CheckName)); } }

    /// <summary>"已译 12 / 300" and, when something needs attention, why.</summary>
    public string Detail { get => _detail; private set => Set(ref _detail, value); }

    /// <summary>
    /// Ticked for batch actions. This is independent of which file is open in the table: the list's single selection
    /// opens a file, the check box only chooses what translate / export / pause / remove apply to (see DocumentSelection).
    /// </summary>
    public bool IsChecked { get => _isChecked; set { if (Set(ref _isChecked, value)) Raise(nameof(CheckedState)); } }

    /// <summary>CheckBox.IsChecked is a nullable bool, so the two-way binding goes through this adapter.</summary>
    public bool? CheckedState { get => _isChecked; set => IsChecked = value == true; }

    public string CheckName => $"勾选 {Display}";

    public static WorkspaceDocument From(JsonElement summary)
    {
        var item = new WorkspaceDocument();
        item.Update(summary);
        return item;
    }

    public void Update(JsonElement summary)
    {
        Id = summary.Str("document_id", Id);
        Path = summary.Str("path", Path);
        Revision = summary.Int("revision", Revision);
        RowCount = (int)summary.Int("row_count", RowCount);
        TranslatedCount = (int)summary.Int("translated_count", TranslatedCount);
        UntranslatedCount = (int)summary.Int("untranslated_count", UntranslatedCount);
        DiagnosticCount = (int)summary.Int("diagnostic_count", DiagnosticCount);
        CanUndo = summary.Bool("can_undo");
        CanRedo = summary.Bool("can_redo");
        Running = summary.Bool("running");
        Error = summary.Str("error");
        SourceState = summary.Str("source_state", "ok");
        var link = summary.Obj("video_link");
        VideoState = link.Str("state");
        VideoPath = link.Str("video_path");
        VideoCandidates = link.Strings("candidates");
        Title = summary.Str("title", Title);
        var parts = new List<string> { DocumentLabels.Progress(TranslatedCount, RowCount) };
        if (SourceState == "changed") parts.Add("源文件已变化");
        else if (SourceState == "missing") parts.Add("源文件缺失");
        else if (Error.Length > 0) parts.Add("有错误");
        if (DiagnosticCount > 0) parts.Add($"{DiagnosticCount} 处结构问题");
        if (VideoState == "linked") parts.Add("已关联视频");
        else if (VideoState == "ambiguous") parts.Add("待选视频");
        Detail = string.Join(" · ", parts);
        Raise(nameof(Path));
        RaiseState();
    }

    private void RaiseState()
    {
        Raise(nameof(StatusKey));
        Raise(nameof(StateLabel));
        Raise(nameof(StateKind));
        Raise(nameof(ProgressPercent));
        Raise(nameof(ShowProgress));
    }
}

/// <summary>One subtitle row. Revision is the host's per-row revision, used for conflict checks.</summary>
public sealed class WorkspaceRow : ObservableBase
{
    private string _translation = string.Empty;
    private string _status = "pending";
    private bool _hasDraft;

    public string RowId { get; private set; } = string.Empty;
    public int Number { get; private set; }
    public string Start { get; private set; } = string.Empty;
    public string End { get; private set; } = string.Empty;
    public string Source { get; private set; } = string.Empty;
    public long Revision { get; private set; }
    public string Provenance { get; private set; } = string.Empty;

    public string Translation { get => _translation; private set { if (Set(ref _translation, value)) RaiseDisplay(); } }
    public string Status { get => _status; private set { if (Set(ref _status, value)) RaiseDisplay(); } }

    /// <summary>The row has translation text in the editor that was not submitted yet (shown as a dot in the table).</summary>
    public bool HasDraft { get => _hasDraft; set { if (Set(ref _hasDraft, value)) Raise(nameof(AutomationName)); } }

    public Visibility TranslationVisibility => Status == "pending" ? Visibility.Collapsed : Visibility.Visible;
    public Visibility PendingVisibility => Status == "pending" ? Visibility.Visible : Visibility.Collapsed;
    public string StatusText => Status switch { "translated" => "", "empty" => "（翻译为空）", _ => "（未翻译）" };
    public string AutomationName => $"第 {Number} 行，{(Status == "translated" ? "已翻译" : Status == "empty" ? "翻译为空" : "未翻译")}{(HasDraft ? "，有未提交的修改" : string.Empty)}";

    private void RaiseDisplay()
    {
        Raise(nameof(TranslationVisibility));
        Raise(nameof(PendingVisibility));
        Raise(nameof(StatusText));
        Raise(nameof(AutomationName));
    }

    public static WorkspaceRow From(JsonElement row)
    {
        var item = new WorkspaceRow();
        item.Update(row);
        return item;
    }

    public void Update(JsonElement row)
    {
        RowId = row.Str("row_id", RowId);
        Number = (int)row.Int("number", Number);
        Start = row.Str("start", Start);
        End = row.Str("end", End);
        Source = row.Str("source", Source);
        Revision = row.Int("revision", Revision);
        Provenance = row.Str("provenance", Provenance);
        Translation = row.Str("translation", Translation);
        Status = row.Str("status", Status);
    }

    /// <summary>Takes the host values of a freshly read copy of the same row (the row object and its container stay).</summary>
    public void CopyFrom(WorkspaceRow other)
    {
        Number = other.Number;
        Start = other.Start;
        End = other.End;
        Source = other.Source;
        Revision = other.Revision;
        Provenance = other.Provenance;
        Translation = other.Translation;
        Status = other.Status;
    }
}
