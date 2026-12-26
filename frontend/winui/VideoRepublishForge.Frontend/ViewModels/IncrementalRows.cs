using System.Collections.ObjectModel;

namespace VideoRepublishForge.Frontend.ViewModels;

/// <summary>
/// The rows of the open subtitle file as ONE growing window onto the host's list (Q7, option A: no pages). The window is a run of
/// neighbouring rows: <see cref="Start"/> is the host offset of the first one, <see cref="Cursor"/> the host-returned offset of the next
/// row to ask for. Rows are added at the end while the user scrolls (<see cref="TryAppend"/>), in front when the user asks for the rows
/// above (<see cref="TryPrepend"/>), and a "jump to row N" simply starts a new window there (<see cref="Reset"/>).
/// <para>
/// The host answers in pages that may be shorter than the request (a byte budget), so nothing here assumes a fixed page size: the
/// next request always starts at the cursor the host returned and the full count (<see cref="Total"/>) comes from the host too. Every
/// request carries the <see cref="Generation"/> it was made in; an answer from before a <see cref="Reset"/> (another file, another
/// filter, a jump) or one that does not continue the window is dropped. No WinUI types: the tests project links this file.
/// </para>
/// </summary>
/// <typeparam name="T">The row view model (one per host row).</typeparam>
internal sealed class IncrementalRows<T> where T : class
{
    private readonly Func<T, string> _idOf;
    private readonly Action<T, T> _merge;

    /// <param name="idOf">The host row id of an item.</param>
    /// <param name="merge">Copies the fresh values of the second item into the first one (a row that is already shown is updated in place, so its container and the selection survive).</param>
    public IncrementalRows(Func<T, string> idOf, Action<T, T> merge)
    {
        _idOf = idOf;
        _merge = merge;
    }

    public ObservableCollection<T> Items { get; } = new();

    /// <summary>Host offset of <c>Items[0]</c> in the filtered list.</summary>
    public int Start { get; private set; }

    /// <summary>The host's offset for the next row after the window (<c>next_offset</c> of the last answer).</summary>
    public int Cursor { get; private set; }

    /// <summary>Number of rows of the filtered list (the host's count, not what is loaded).</summary>
    public int Total { get; private set; }

    /// <summary>Identifies the window: every <see cref="Reset"/> starts a new one.</summary>
    public long Generation { get; private set; }

    public bool HasMore => Cursor < Total;
    public bool HasPrevious => Start > 0;

    /// <summary>Starts an empty window at the host offset <paramref name="startOffset"/> and returns its generation for the requests that follow.</summary>
    public long Reset(int startOffset)
    {
        Items.Clear();
        Start = Math.Max(0, startOffset);
        Cursor = Start;
        Total = 0;
        return ++Generation;
    }

    /// <summary>
    /// Adds the answer to a request made at <see cref="Cursor"/> to the end of the window. False (and nothing changed) when the answer is
    /// old: another generation, or an offset that does not start where the window ends.
    /// </summary>
    public bool TryAppend(long generation, int offset, IReadOnlyList<T> rows, int total, int nextOffset)
    {
        if (generation != Generation || offset != Cursor) return false;
        foreach (var row in rows) Items.Add(row);
        Total = Math.Max(0, total);
        // An empty answer ends the loading even if the count still says there is more (a host that disagrees must not make us ask forever).
        Cursor = rows.Count == 0 ? Math.Max(Cursor, Total) : Math.Max(nextOffset, offset + rows.Count);
        return true;
    }

    /// <summary>
    /// Puts rows that END exactly where the window starts in front of it. <paramref name="rows"/> are the rows from
    /// <paramref name="offset"/> up to <see cref="Start"/> (the caller joins short host pages first). False when they do not fit.
    /// </summary>
    public bool TryPrepend(long generation, int offset, IReadOnlyList<T> rows, int total)
    {
        if (generation != Generation || rows.Count == 0 || offset < 0 || offset + rows.Count != Start) return false;
        for (var i = 0; i < rows.Count; i++) Items.Insert(i, rows[i]);
        Start = offset;
        Total = Math.Max(0, total);
        return true;
    }

    /// <summary>
    /// Brings the window up to date after the host changed rows (a translation arrived, an edit, an undo): <paramref name="rows"/> are the
    /// rows from <see cref="Start"/> on. Rows that are the same as before are updated in place; if the set of rows changed, the window
    /// is rebuilt from them. After <see cref="RefreshResult.Rebuilt"/> the caller restores the selection from row ids.
    /// </summary>
    public RefreshResult Refresh(long generation, IReadOnlyList<T> rows, int total, int nextOffset)
    {
        if (generation != Generation) return RefreshResult.Stale;
        Total = Math.Max(0, total);
        Cursor = rows.Count == 0 ? Math.Max(Start, Total) : Math.Max(nextOffset, Start + rows.Count);
        var same = Items.Count == rows.Count && Items.Zip(rows, (a, b) => _idOf(a) == _idOf(b)).All(equal => equal);
        if (same)
        {
            for (var i = 0; i < rows.Count; i++) _merge(Items[i], rows[i]);
            return RefreshResult.Updated;
        }
        Items.Clear();
        foreach (var row in rows) Items.Add(row);
        return RefreshResult.Rebuilt;
    }

    /// <summary>
    /// Updates a stretch of the window in place: <paramref name="rows"/> are the fresh rows for the window positions starting at
    /// <paramref name="fromIndex"/>. Used while a translation is running, so only what the user can see is re-read. If a fresh row is not the
    /// row at that position (rows were merged, deleted or moved), nothing is changed and <see cref="RefreshResult.Rebuilt"/> says the caller
    /// has to refresh the whole window.
    /// </summary>
    public RefreshResult RefreshRange(long generation, int fromIndex, IReadOnlyList<T> rows, int total)
    {
        if (generation != Generation) return RefreshResult.Stale;
        if (fromIndex < 0 || fromIndex + rows.Count > Items.Count) return RefreshResult.Rebuilt;
        for (var i = 0; i < rows.Count; i++)
            if (_idOf(Items[fromIndex + i]) != _idOf(rows[i])) return RefreshResult.Rebuilt;
        for (var i = 0; i < rows.Count; i++) _merge(Items[fromIndex + i], rows[i]);
        Total = Math.Max(0, total);
        return RefreshResult.Updated;
    }

    /// <summary>The loaded row with this host number (1-based position in the whole file), if it is in the window.</summary>
    public T? Find(Func<T, bool> predicate) => Items.FirstOrDefault(predicate);

    /// <summary>
    /// Where a window for "jump to row <paramref name="rowNumber"/>" starts: a little above the row so it has context, never below 0.
    /// The number is the 1-based row number of the file, which is its offset + 1 in the unfiltered list.
    /// </summary>
    public static int JumpStart(int rowNumber, int context = 20) => Math.Max(0, rowNumber - 1 - Math.Max(0, context));

    /// <summary>How far back to ask when the user wants the rows above the window: up to <paramref name="pageRows"/> rows ending at <paramref name="start"/>.</summary>
    public static (int Offset, int Limit) PreviousRequest(int start, int pageRows)
    {
        var limit = Math.Min(Math.Max(1, pageRows), Math.Max(0, start));
        return (start - limit, limit);
    }
}

/// <summary>The outcome of <see cref="IncrementalRows{T}.Refresh"/>.</summary>
internal enum RefreshResult { Stale, Updated, Rebuilt }
