namespace VideoRepublishForge.Frontend.Infrastructure;

public enum NoticeSeverity { Info, Success, Warning, Error }

/// <summary>One global notice. <see cref="Id"/> is the de-duplication key: posting the same id again replaces the earlier notice.</summary>
public sealed record NoticeItem(
    string Id, NoticeSeverity Severity, string Message, string? Title = null, string? ActionText = null, Action? Action = null);

/// <summary>
/// The logic of the global notice stack, without any WinUI type (so the tests project links this file as it is).
/// A notice stays "active" (visible in the shell stack) until it is dismissed or its time is up, and always ends up in the
/// "recent" list (newest first, <see cref="RecentLimit"/> entries) that the user can look at later.
///
/// Rules (docs/winui-ui-parity-plan-20261030.md section 3.4): information and success disappear after 4 s, a warning after 8 s, an
/// error never disappears by itself. The clock is passed in (milliseconds of a monotonic counter) so the rules are testable.
/// </summary>
public sealed class NoticeCenter
{
    public const int RecentLimit = 20;
    public const int ActiveLimit = 4;

    private sealed class Entry
    {
        public required NoticeItem Item;
        public long? DueMs;
    }

    private readonly List<Entry> _active = new();
    private readonly List<NoticeItem> _recent = new();
    private long _serial;

    /// <summary>Raised after the active or the recent list changed.</summary>
    public event Action? Changed;

    /// <summary>How long a notice of this severity stays visible; null = until the user closes it.</summary>
    public static TimeSpan? AutoDismissAfter(NoticeSeverity severity) => severity switch
    {
        NoticeSeverity.Info or NoticeSeverity.Success => TimeSpan.FromSeconds(4),
        NoticeSeverity.Warning => TimeSpan.FromSeconds(8),
        _ => null,
    };

    /// <summary>Visible notices, oldest first (the newest is shown last).</summary>
    public IReadOnlyList<NoticeItem> Active => _active.Select(entry => entry.Item).ToList();

    /// <summary>The last notices, newest first.</summary>
    public IReadOnlyList<NoticeItem> Recent => _recent.ToList();

    /// <summary>The earliest time at which <see cref="Tick"/> will remove something (null = nothing is timed).</summary>
    public long? NextDueMs => _active.Where(entry => entry.DueMs is not null).Select(entry => entry.DueMs).Min();

    /// <summary>
    /// Shows <paramref name="item"/>. Returns false when it replaced an active notice with the same id (that notice keeps its place
    /// but gets the new content and a fresh timer). A notice without text is ignored (returns false, nothing changes).
    /// </summary>
    public bool Post(NoticeItem item, long nowMs)
    {
        if (string.IsNullOrWhiteSpace(item.Message) && string.IsNullOrWhiteSpace(item.Title)) return false;
        if (string.IsNullOrEmpty(item.Id)) item = item with { Id = $"notice-{++_serial}" };
        var due = AutoDismissAfter(item.Severity) is { } after ? nowMs + (long)after.TotalMilliseconds : (long?)null;

        _recent.RemoveAll(existing => existing.Id == item.Id);
        _recent.Insert(0, item);
        if (_recent.Count > RecentLimit) _recent.RemoveRange(RecentLimit, _recent.Count - RecentLimit);

        var replaced = false;
        var index = _active.FindIndex(entry => entry.Item.Id == item.Id);
        if (index >= 0)
        {
            _active[index].Item = item;
            _active[index].DueMs = due;
            replaced = true;
        }
        else
        {
            _active.Add(new Entry { Item = item, DueMs = due });
            while (_active.Count > ActiveLimit)
            {
                // Make room by dropping the oldest notice that is not an error; only if all are errors, the oldest of them.
                var drop = _active.FindIndex(entry => entry.Item.Severity != NoticeSeverity.Error);
                _active.RemoveAt(drop < 0 ? 0 : drop);
            }
        }
        Changed?.Invoke();
        return !replaced;
    }

    /// <summary>Closes the visible notice with this id (it stays in the recent list). Returns whether there was one.</summary>
    public bool Dismiss(string id)
    {
        if (_active.RemoveAll(entry => entry.Item.Id == id) == 0) return false;
        Changed?.Invoke();
        return true;
    }

    /// <summary>Removes the notices whose time is up and returns their ids.</summary>
    public IReadOnlyList<string> Tick(long nowMs)
    {
        var due = _active.Where(entry => entry.DueMs is { } at && at <= nowMs).Select(entry => entry.Item.Id).ToList();
        if (due.Count == 0) return due;
        _active.RemoveAll(entry => entry.DueMs is { } at && at <= nowMs);
        Changed?.Invoke();
        return due;
    }

    /// <summary>Empties the recent list (the visible notices stay).</summary>
    public void ClearRecent()
    {
        if (_recent.Count == 0) return;
        _recent.Clear();
        Changed?.Invoke();
    }
}
