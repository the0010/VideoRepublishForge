using System.Collections.ObjectModel;
using System.Text;
using System.Text.RegularExpressions;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// The line store behind the log viewer, without any WinUI type (the tests project links this file as it is). It appends
/// incrementally, never holds more than <see cref="Capacity"/> lines (the oldest are dropped) and removes terminal colour escape
/// sequences. <see cref="Items"/> is observable so a list can show it without rebuilding.
/// </summary>
public sealed partial class LogBuffer
{
    public const int DefaultCapacity = 2000;

    [GeneratedRegex("\u001b\\[[0-9;?]*[ -/]*[@-~]")]
    private static partial Regex AnsiSequence();

    public LogBuffer(int capacity = DefaultCapacity)
    {
        Capacity = Math.Max(1, capacity);
        Items = new ObservableCollection<string>();
    }

    public int Capacity { get; }
    public ObservableCollection<string> Items { get; }
    public int Count => Items.Count;

    /// <summary>Lines ever appended, including the ones dropped for capacity.</summary>
    public long TotalAppended { get; private set; }

    /// <summary>Lines dropped because the buffer was full.</summary>
    public long Dropped { get; private set; }

    /// <summary>Splits <paramref name="text"/> into lines (CR LF, LF and CR), strips colour codes, and appends them. Returns the line count.</summary>
    public int Append(string? text)
    {
        if (string.IsNullOrEmpty(text)) return 0;
        var lines = Split(text);
        foreach (var line in lines) Items.Add(line);
        TotalAppended += lines.Count;
        Trim();
        return lines.Count;
    }

    public int AppendRange(IEnumerable<string> texts)
    {
        var count = 0;
        foreach (var text in texts)
        {
            if (string.IsNullOrEmpty(text)) continue;
            var lines = Split(text);
            foreach (var line in lines) Items.Add(line);
            TotalAppended += lines.Count;
            count += lines.Count;
        }
        Trim();
        return count;
    }

    public void Clear() => Items.Clear();

    public string ToText() => string.Join(Environment.NewLine, Items);

    private void Trim()
    {
        var excess = Items.Count - Capacity;
        if (excess <= 0) return;
        for (var i = 0; i < excess; i++) Items.RemoveAt(0);
        Dropped += excess;
    }

    /// <summary>Lines of <paramref name="text"/> without colour codes; one trailing line break does not add an empty line.</summary>
    public static IReadOnlyList<string> Split(string text)
    {
        var clean = AnsiSequence().Replace(text, string.Empty).Replace("\r\n", "\n").Replace('\r', '\n');
        if (clean.EndsWith('\n')) clean = clean[..^1];
        var lines = new List<string>();
        var builder = new StringBuilder();
        foreach (var ch in clean)
        {
            if (ch == '\n') { lines.Add(builder.ToString()); builder.Clear(); }
            else builder.Append(ch);
        }
        lines.Add(builder.ToString());
        return lines;
    }


    /// <summary>
    /// A task reports the last lines of its log with every update, so the same lines come again and again. This returns only the lines of
    /// <paramref name="tail"/> that are new: the part after the longest stretch where the end of <paramref name="previous"/> equals the start
    /// of <paramref name="tail"/>. With no overlap every line is new (the log moved on by more than the tail holds, or the task is another one).
    /// </summary>
    public static IReadOnlyList<string> NewLines(IReadOnlyList<string> previous, IReadOnlyList<string> tail)
    {
        if (tail.Count == 0) return tail;
        for (var overlap = Math.Min(previous.Count, tail.Count); overlap > 0; overlap--)
        {
            var same = true;
            for (var i = 0; i < overlap && same; i++) same = previous[previous.Count - overlap + i] == tail[i];
            if (same) return tail.Skip(overlap).ToList();
        }
        return tail;
    }
    /// <summary>
    /// Whether a scroll position counts as "at the end" (the viewer then keeps following new lines): the remaining distance to the end
    /// is within <paramref name="tolerance"/>. A list that fits in its viewport is always at the end.
    /// </summary>
    public static bool IsAtTail(double verticalOffset, double viewportHeight, double extentHeight, double tolerance = 24)
    {
        if (extentHeight <= viewportHeight + 0.5) return true;
        return extentHeight - (verticalOffset + viewportHeight) <= tolerance;
    }
}
