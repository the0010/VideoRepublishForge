namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Edge detection for the submission page's host snapshots, with no WinUI types so the unit tests can compile it.
/// The host sends a snapshot about every 0.4 s while an upload runs, and several of its fields are LEVELS (a note that
/// stays the same for minutes). Reacting to a level on every snapshot re-applies option lists over the user's edits
/// and shows the same notice again after the user closed it; the page must react to the CHANGE instead.
/// </summary>
internal sealed class SubmissionReloadEdge
{
    private bool _categoriesBusy;
    private string _draftsNotice = string.Empty;

    /// <summary>
    /// True exactly once per category refresh: when <c>categories_busy</c> goes from true to false. The first snapshot
    /// after the page starts (busy already false) is not an edge, and neither is a long run of false snapshots.
    /// </summary>
    public bool CategoriesRefreshFinished(bool busyNow)
    {
        var finished = _categoriesBusy && !busyNow;
        _categoriesBusy = busyNow;
        return finished;
    }

    /// <summary>
    /// True when <paramref name="notice"/> is non-empty and differs from the last one seen, so a warning that the user
    /// closed is not shown again by the next snapshot. An empty notice resets the memory: the same text appearing again
    /// later is a new occurrence and is shown.
    /// </summary>
    public bool DraftsNoticeChanged(string notice)
    {
        if (notice == _draftsNotice) return false;
        _draftsNotice = notice;
        return notice.Length > 0;
    }

    /// <summary>
    /// The language for a newly added subtitle: the first one of <paramref name="available"/> (host order) that no existing
    /// row uses, so adding a second track never trips the "same language twice" validation. When every language is used,
    /// the first available one (the user can still change it); <paramref name="fallback"/> when the list is empty.
    /// </summary>
    public static string FirstUnusedLanguage(IEnumerable<string> available, IEnumerable<string?> used, string fallback = "zh")
    {
        var taken = used.Where(code => !string.IsNullOrEmpty(code)).ToHashSet();
        string? first = null;
        foreach (var code in available)
        {
            first ??= code;
            if (!taken.Contains(code)) return code;
        }
        return first ?? fallback;
    }
}
