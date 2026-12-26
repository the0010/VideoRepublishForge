using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.ViewModels;

/// <summary>Content of a row that a structural edit (merge) changes and undo must restore.</summary>
public sealed record RowSnapshot(int EndMs, string Source, string Translation, bool MachineTranslated);

/// <summary>
/// View model for one subtitle row. The row identity (<see cref="Id"/>) is stable; the display
/// <see cref="Number"/> is renumbered after structural edits.
/// Text typed into the translation box is held as a <see cref="Draft"/> here (not only in the
/// TextBox), so virtualization recycling the container never loses what the user is typing.
/// </summary>
public sealed class SubtitleRowViewModel : ObservableBase
{
    private int _number;
    private int _startMs;
    private int _endMs;
    private string _source;
    private string _translation;
    private string? _draft;
    private bool _machineTranslated;
    private bool _incomingRejected;
    private int _revision;

    public SubtitleRowViewModel(SubtitleRow row)
    {
        Id = row.Id;
        _number = row.Number;
        _startMs = row.StartMs;
        _endMs = row.EndMs;
        _source = row.Source;
        _translation = row.Translation;
    }

    public SubtitleDocumentSession? Owner { get; internal set; }

    public long Id { get; }

    /// <summary>Increments on every content change; used to reject stale automatic results.</summary>
    public int Revision => _revision;

    public int Number
    {
        get => _number;
        set
        {
            if (Set(ref _number, value))
            {
                Raise(nameof(AutomationLabel));
            }
        }
    }

    public int StartMs => _startMs;

    public int EndMs => _endMs;

    public string Source => _source;

    public string TimeCodeText =>
        TimeCode.Format(_startMs) + "\n" + TimeCode.Format(_endMs);

    public bool IsTimeCodeInvalid => !(_startMs >= 0 && _endMs > _startMs);

    public string TimeCodeStatusText => IsTimeCodeInvalid ? "时间码无效" : string.Empty;

    /// <summary>Last committed translation.</summary>
    public string Translation => _translation;

    public string? Draft => _draft;

    public bool HasDraft => _draft is not null;

    public bool IsEditing => _draft is not null;
    public bool IsCompositionActive { get; set; }

    public bool IsMachineTranslated => _machineTranslated;

    public string DisplayTranslation => _draft ?? _translation;

    public string StateText
    {
        get
        {
            if (_draft is not null)
            {
                return "编辑中（未提交）";
            }

            if (_incomingRejected)
            {
                return "已拒绝过期的自动结果";
            }

            if (_machineTranslated)
            {
                return "自动翻译";
            }

            return _translation.Length == 0 ? "未翻译" : string.Empty;
        }
    }

    public string AutomationLabel => $"第 {_number} 行";

    /// <summary>Screen readers announce a ListViewItem using the item's ToString().</summary>
    public override string ToString()
    {
        var preview = _source.Replace('\n', ' ');
        if (preview.Length > 60)
        {
            preview = preview.Substring(0, 60) + "…";
        }

        return $"第 {_number} 行，{TimeCode.Format(_startMs)}，原文：{preview}，译文：{(DisplayTranslation.Length == 0 ? "空" : "有内容")}";
    }

    public void SetDraft(string? text)
    {
        // WinUI TextBox reports line breaks as '\r'; the document model uses '\n'.
        var value = (text ?? string.Empty).Replace("\r\n", "\n").Replace('\r', '\n');
        var next = value == _translation ? null : value;
        if (next == _draft)
        {
            return;
        }

        _draft = next;
        Raise(nameof(Draft));
        Raise(nameof(HasDraft));
        Raise(nameof(IsEditing));
        Raise(nameof(DisplayTranslation));
        Raise(nameof(StateText));
    }

    public void DiscardDraft()
    {
        if (_draft is null)
        {
            return;
        }

        _draft = null;
        Raise(nameof(Draft));
        Raise(nameof(HasDraft));
        Raise(nameof(IsEditing));
        Raise(nameof(DisplayTranslation));
        Raise(nameof(StateText));
    }

    /// <summary>Sets the committed translation (user commit, undo/redo, batch fill). Clears any draft.</summary>
    public void SetTranslation(string value, bool machineTranslated)
    {
        _translation = value;
        _draft = null;
        _machineTranslated = machineTranslated;
        _incomingRejected = false;
        _revision++;
        RaiseContentChanged();
    }

    /// <summary>
    /// Applies an automatic (machine) result only if the row is untouched since the request
    /// was issued: no draft, same revision, still empty. Otherwise the stale result is rejected.
    /// </summary>
    public bool TryApplyIncoming(string text, int expectedRevision)
    {
        if (_draft is not null || IsCompositionActive || _revision != expectedRevision || _translation.Length != 0)
        {
            _incomingRejected = true;
            Raise(nameof(StateText));
            return false;
        }

        SetTranslation(text, machineTranslated: true);
        return true;
    }

    public RowSnapshot Capture() => new(_endMs, _source, _translation, _machineTranslated);

    public void Restore(RowSnapshot snapshot)
    {
        _endMs = snapshot.EndMs;
        _source = snapshot.Source;
        _translation = snapshot.Translation;
        _machineTranslated = snapshot.MachineTranslated;
        _draft = null;
        _incomingRejected = false;
        _revision++;
        RaiseContentChanged();
    }

    public void ApplyMerged(int endMs, string source, string translation)
    {
        _endMs = endMs;
        _source = source;
        _translation = translation;
        _machineTranslated = false;
        _draft = null;
        _incomingRejected = false;
        _revision++;
        RaiseContentChanged();
    }

    private void RaiseContentChanged()
    {
        Raise(nameof(EndMs));
        Raise(nameof(Source));
        Raise(nameof(TimeCodeText));
        Raise(nameof(IsTimeCodeInvalid));
        Raise(nameof(TimeCodeStatusText));
        Raise(nameof(Translation));
        Raise(nameof(Draft));
        Raise(nameof(HasDraft));
        Raise(nameof(IsEditing));
        Raise(nameof(IsMachineTranslated));
        Raise(nameof(DisplayTranslation));
        Raise(nameof(StateText));
    }
}
