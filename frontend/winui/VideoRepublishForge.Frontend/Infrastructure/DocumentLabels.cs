namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>What the file list knows about one document when it chooses the state of the row (all of it comes from the host).</summary>
/// <param name="Running">The host's summary flag: a run currently owns the document.</param>
/// <param name="SourceState">ok / changed / missing (T14).</param>
/// <param name="HasError">The summary carries a last error.</param>
/// <param name="TaskStatus">The status of the document inside the current or last translation task (waiting / running / success / incomplete / stopped / error / paused), or null when no task mentions it.</param>
internal readonly record struct DocumentFacts(bool Running, string SourceState, bool HasError, int Translated, int Untranslated, string? TaskStatus);

/// <summary>The state of a file row: a stable <see cref="Key"/> (for the filter), the words shown, and the badge look.</summary>
internal readonly record struct DocumentState(string Key, string Label, BadgeKind Kind);

/// <summary>
/// Names and states of the translation page's file list, with no WinUI types so the unit tests can compile it. The names follow the Qt list
/// (<c>gui/components/translation_document_list.py</c>): two files with the same name in different folders get the shortest parent folder
/// path that tells them apart. The state of a row comes from the host's summary and the files of the translation task; this class only
/// chooses the words and the badge, it decides nothing about the run.
/// </summary>
internal static class DocumentLabels
{
    /// <summary>The last path segment; both separators are understood because the host sends Windows paths.</summary>
    public static string FileName(string path)
    {
        var parts = Segments(path);
        return parts.Length == 0 ? path : parts[^1];
    }

    private static string[] Segments(string path) =>
        path.Split(new[] { '/', '\\' }, StringSplitOptions.RemoveEmptyEntries);

    /// <summary>The parent folders of a path, outermost first (the file name is not included).</summary>
    private static string[] ParentParts(string path)
    {
        var parts = Segments(path);
        return parts.Length <= 1 ? Array.Empty<string>() : parts[..^1];
    }

    private static string LastParts(string[] parts, int depth) =>
        parts.Length == 0 ? string.Empty : string.Join("/", parts.Skip(Math.Max(0, parts.Length - depth)));

    /// <summary>
    /// The text that tells <paramref name="path"/> from the other paths with the same file name: the last 1, 2, 3 ... folders, the first
    /// count that no other same-name path shares. Empty when the name is unique; the whole path when no folder count is enough.
    /// </summary>
    public static string DistinguishingParent(string path, IReadOnlyList<string> sameNamePaths)
    {
        if (sameNamePaths.Count <= 1) return string.Empty;
        var own = ParentParts(path);
        var others = sameNamePaths.Select(ParentParts).ToList();
        var deepest = others.Count == 0 ? 0 : others.Max(parts => parts.Length);
        for (var depth = 1; depth <= deepest; depth++)
        {
            var suffix = LastParts(own, depth);
            if (suffix.Length == 0) continue;
            if (others.Count(parts => string.Equals(LastParts(parts, depth), suffix, StringComparison.OrdinalIgnoreCase)) == 1) return suffix;
        }
        return path;
    }

    /// <summary>
    /// Display names for a set of documents: the host's <c>Title</c> (the file name) and, for files whose name is shared, " · folder".
    /// The result is keyed by document id.
    /// </summary>
    public static IReadOnlyDictionary<string, string> Titles(IEnumerable<(string Id, string Path, string Title)> documents)
    {
        var list = documents.ToList();
        var groups = list.GroupBy(item => FileName(item.Path), StringComparer.OrdinalIgnoreCase)
            .ToDictionary(group => group.Key, group => group.Select(item => item.Path).ToList(), StringComparer.OrdinalIgnoreCase);
        var result = new Dictionary<string, string>();
        foreach (var item in list)
        {
            var name = item.Title.Length > 0 ? item.Title : FileName(item.Path);
            var suffix = DistinguishingParent(item.Path, groups[FileName(item.Path)]);
            result[item.Id] = suffix.Length > 0 ? $"{name} · {suffix}" : name;
        }
        return result;
    }

    /// <summary>
    /// The state of a row. A running or waiting task status wins over what the summary says, because it is the more recent fact; a document
    /// that no task mentions is described by its counts. A partly translated file is "可继续" (resumable), not an error.
    /// </summary>
    public static DocumentState State(DocumentFacts facts)
    {
        if (facts.TaskStatus == "running" || facts.Running) return new("running", "翻译中", BadgeKind.Running);
        if (facts.TaskStatus == "waiting") return new("waiting", "等待", BadgeKind.Neutral);
        if (facts.TaskStatus == "paused") return new("paused", "已暂停", BadgeKind.Paused);
        if (facts.TaskStatus == "error") return new("attention", "失败", BadgeKind.Failed);
        if (facts.SourceState != "ok" || facts.HasError) return new("attention", "需要处理", BadgeKind.Failed);
        if (facts.Translated <= 0) return new("new", "未开始", BadgeKind.Neutral);
        if (facts.Untranslated <= 0) return new("done", "已完成", BadgeKind.Completed);
        return new("partial", "可继续", BadgeKind.Paused);
    }

    /// <summary>The choices of the state filter, in menu order. "all" shows everything.</summary>
    public static IReadOnlyList<(string Key, string Label)> Filters { get; } = new (string, string)[]
    {
        ("all", "全部"), ("new", "未开始"), ("waiting", "等待"), ("running", "翻译中"), ("paused", "已暂停"),
        ("partial", "可继续"), ("done", "已完成"), ("attention", "需要处理"),
    };

    public static bool Matches(string filterKey, DocumentState state) => filterKey == "all" || filterKey == state.Key;

    public static string FilterLabel(string filterKey) => Filters.FirstOrDefault(item => item.Key == filterKey).Label ?? "全部";

    /// <summary>"已译 12 / 300"; the second line of a file row begins with it.</summary>
    public static string Progress(int translated, int total) => $"已译 {translated:N0} / {total:N0}";
}

/// <summary>The resolved automatic scope: ticked files if any, otherwise the open file.</summary>
public enum TranslateScope { Current, Checked }

/// <summary>Counts of the files in one scope (files, and the rows translated / not yet translated in them).</summary>
public readonly record struct ScopeFacts(int Files, int Translated, int Untranslated);

/// <summary>
/// What the page's one primary action is right now: its words (they name the scope), whether it can be pressed, what it does
/// (<see cref="Kind"/>: "start" translates, "export" writes the finished translation) and the scope it was worked out for.
/// </summary>
public readonly record struct PrimaryAction(string Text, bool Enabled, string Kind, TranslateScope Scope, string Tip);

public static class PrimaryActions
{
    /// <summary>
    /// The primary action automatically uses ticked files if any, otherwise the open file, and names that scope ("开始翻译（所选 3 个）"):
    /// translate when something is untranslated, export when everything in the scope is translated, nothing while the scope is empty.
    /// </summary>
    public static PrimaryAction For(ScopeFacts current, ScopeFacts ticked)
    {
        var scope = ticked.Files > 0 ? TranslateScope.Checked : TranslateScope.Current;
        var facts = scope == TranslateScope.Checked ? ticked : current;
        var name = scope switch
        {
            TranslateScope.Checked => $"所选 {facts.Files} 个",
            _ => "当前文件",
        };
        if (facts.Files == 0)
        {
            return new PrimaryAction($"开始翻译（{name}）", false, "start", scope, "先添加并打开一个字幕文件。");
        }
        if (facts.Untranslated <= 0)
            return new PrimaryAction($"导出译文（{name}）", true, "export", scope, "范围内的字幕已全部翻译；导出译文 SRT，或在“任务操作”里整篇重译。");
        var verb = facts.Translated > 0 ? "继续翻译" : "开始翻译";
        return new PrimaryAction($"{verb}（{name}）", true, "start", scope,
            facts.Translated > 0 ? "只翻译还没有译文的行，已有译文保留。" : "翻译范围内所有字幕行。");
    }
}
