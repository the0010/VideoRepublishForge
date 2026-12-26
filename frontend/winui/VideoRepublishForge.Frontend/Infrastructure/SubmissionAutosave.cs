namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>Where the form of the open submission entry stands against the host (what the command bar's save text says).</summary>
internal enum AutosaveState
{
    /// <summary>The form shows what the host holds; nothing was edited yet.</summary>
    Clean,
    /// <summary>Edited, waiting for the debounce to run out (or for a retry after a failure).</summary>
    Pending,
    /// <summary>One <c>submission.update</c> request is in flight.</summary>
    Saving,
    /// <summary>The last edit was saved by the autosave.</summary>
    Saved,
    /// <summary>The host refused or could not be reached; the input stays in the form and the next edit (or "保存") tries again.</summary>
    Failed,
    /// <summary>The entry was changed elsewhere and refreshing the revision did not help.</summary>
    Conflict,
}

/// <summary>
/// The state machine of the submission form's autosave (Q10), with no WinUI type so the unit tests can compile it. The page owns the
/// timer and the requests; this class decides WHEN to save and what the answer means:
/// <list type="bullet">
/// <item>Edits restart a 500 ms debounce, but never postpone a save beyond <see cref="MaxWaitMs"/> since the first unsaved edit
/// (typing for a long time still saves now and then).</item>
/// <item>Only one request is in flight. Edits made while it runs keep the state "pending": the answer of the request saved the
/// version it was sent with, so <see cref="Succeeded"/> reports that another round is needed instead of calling the form saved.</item>
/// <item>Every save carries <see cref="ExpectedRevision"/>; the host answers a stale one with <c>revision_conflict</c>. Because the host also
/// raises the revision for things the user did not type (a suggestion arrived, a subtitle was found), a conflict is answered once with
/// the host's fresh revision before it is reported (<see cref="RetryAfterConflict"/>).</item>
/// </list>
/// The late-response rule of <see cref="SubmissionEditState"/> stays the guard for what a reply may write into the inputs.
/// </summary>
internal sealed class SubmissionAutosave
{
    public const int DebounceMs = 500;
    public const int MaxWaitMs = 5000;

    private long _savingVersion;
    private bool _conflictRetried;

    public AutosaveState State { get; private set; } = AutosaveState.Clean;
    public string Error { get; private set; } = string.Empty;

    /// <summary>The revision of the entry the form was filled from (what the next <c>submission.update</c> must carry).</summary>
    public long? ExpectedRevision { get; private set; }

    /// <summary>A save is still owed: edited and not saved, or the last attempt failed.</summary>
    public bool NeedsSave => State is AutosaveState.Pending or AutosaveState.Failed;

    public bool IsSaving => State == AutosaveState.Saving;

    /// <summary>The form was (re)filled from the host's detail of the entry at <paramref name="revision"/>.</summary>
    public void Loaded(long revision)
    {
        State = AutosaveState.Clean;
        Error = string.Empty;
        ExpectedRevision = revision;
        _conflictRetried = false;
    }

    /// <summary>No entry is open.</summary>
    public void Reset()
    {
        State = AutosaveState.Clean;
        Error = string.Empty;
        ExpectedRevision = null;
        _conflictRetried = false;
    }

    /// <summary>The user changed something. While a request runs this only records that the result will not be the last word.</summary>
    public void Edited()
    {
        if (State == AutosaveState.Saving) return;   // Succeeded()/Failed() look at the edit version the request was sent with
        State = AutosaveState.Pending;
    }

    /// <summary>
    /// How long the page should wait before saving: the debounce, shortened so the first unsaved edit never waits more than
    /// <see cref="MaxWaitMs"/> in total.
    /// </summary>
    public static int DelayMs(long millisecondsSinceFirstUnsavedEdit) =>
        (int)Math.Clamp(MaxWaitMs - Math.Max(0, millisecondsSinceFirstUnsavedEdit), 0, DebounceMs);

    /// <summary>
    /// A request is about to be sent for the form as of <paramref name="editVersion"/>. False when nothing needs saving or one is already
    /// in flight (the caller does not send).
    /// </summary>
    public bool Begin(long editVersion)
    {
        if (!NeedsSave) return false;
        _savingVersion = editVersion;
        _conflictRetried = false;
        State = AutosaveState.Saving;
        return true;
    }

    /// <summary>
    /// The host accepted the request and is at <paramref name="hostRevision"/> now. Returns true when the form is fully saved; false when
    /// the user edited again meanwhile, so the state is pending and the page schedules another round.
    /// </summary>
    public bool Succeeded(long currentEditVersion, long hostRevision)
    {
        ExpectedRevision = hostRevision;
        Error = string.Empty;
        if (currentEditVersion == _savingVersion)
        {
            State = AutosaveState.Saved;
            return true;
        }
        State = AutosaveState.Pending;
        return false;
    }

    /// <summary>The request failed; the input stays where it is.</summary>
    public void Failed(string message)
    {
        State = AutosaveState.Failed;
        Error = message;
    }

    /// <summary>
    /// The host said the revision is stale. True once per save attempt: take the host's current revision and send again. False the second
    /// time (the page then calls <see cref="Conflicted"/>).
    /// </summary>
    public bool RetryAfterConflict(long freshRevision)
    {
        if (_conflictRetried) return false;
        _conflictRetried = true;
        ExpectedRevision = freshRevision;
        return true;
    }

    public void Conflicted(string message)
    {
        State = AutosaveState.Conflict;
        Error = message;
    }

    /// <summary>The text the command bar shows for the save state ("" while nothing happened yet).</summary>
    public string StatusText => State switch
    {
        AutosaveState.Pending => "有未保存的修改…",
        AutosaveState.Saving => "正在保存…",
        AutosaveState.Saved => "已自动保存",
        AutosaveState.Failed => Error.Length > 0 ? $"保存失败：{Error}" : "保存失败",
        AutosaveState.Conflict => Error.Length > 0 ? Error : "稿件已在别处修改，请重新载入后再编辑。",
        _ => string.Empty,
    };

    /// <summary>True when the status is a problem (the page shows it in the warning style).</summary>
    public bool IsProblem => State is AutosaveState.Failed or AutosaveState.Conflict;
}
