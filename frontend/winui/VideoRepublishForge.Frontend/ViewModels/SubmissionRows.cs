using System.Globalization;
using System.Text.Json;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.ViewModels;

/// <summary>How the three panes of the submission workspace are arranged at a width (no WinUI type; the tests project links this file).</summary>
public enum SubmissionLayoutMode
{
    /// <summary>Entries | form | queue side by side.</summary>
    Wide,
    /// <summary>Entries remain docked; the page header switches the right area between form and queue.</summary>
    Medium,
    /// <summary>Entries are a drawer; the page header switches between form and queue.</summary>
    Narrow,
}

public static class SubmissionLayout
{
    /// <summary>Below this width of the whole workspace the entries become a drawer.</summary>
    public const double CompactWidth = 760;

    public const double EntriesWidth = 260;
    public const double QueueWidth = 340;
    public const double SplitterWidth = 5;

    /// <summary>The form and queue share the right area only when that area reaches this width, as in Qt.</summary>
    public const double ContentQueueWidth = 900;
    /// <summary>The workspace width at which the default entries pane still leaves the right area its 900; <see cref="ModeFor"/> subtracts the actual entries pane.</summary>
    public const double WideWidth = EntriesWidth + SplitterWidth + ContentQueueWidth;

    public static SubmissionLayoutMode ModeFor(double width, double entriesWidth = EntriesWidth + SplitterWidth) =>
        double.IsNaN(width) || width <= 0 ? SubmissionLayoutMode.Wide
        : width < CompactWidth ? SubmissionLayoutMode.Narrow
        : width - Math.Max(0, entriesWidth) >= ContentQueueWidth ? SubmissionLayoutMode.Wide : SubmissionLayoutMode.Medium;

    public static bool EntriesDocked(SubmissionLayoutMode mode) => mode != SubmissionLayoutMode.Narrow;
    public static bool QueueDocked(SubmissionLayoutMode mode) => mode == SubmissionLayoutMode.Wide;
    public static bool FormVisible(SubmissionLayoutMode mode, bool queueSelected) => mode == SubmissionLayoutMode.Wide || !queueSelected;
    public static bool QueueVisible(SubmissionLayoutMode mode, bool queueSelected) => mode == SubmissionLayoutMode.Wide || queueSelected;
}

/// <summary>A command a queue row can offer; the row shows one of them inline and the rest in its overflow menu.</summary>
public enum TaskAction { None, OpenArchive, OpenSuspected, OpenCreatorCenter, LoadBack, Resubmit, Cancel, Details, Remove }

/// <summary>Subtitle delivery has its own visible result: a published video may still have subtitle failures.</summary>
public sealed record SubmissionSubtitleStatus(string Text, BadgeKind Kind)
{
    public static SubmissionSubtitleStatus From(JsonElement task)
    {
        if (task.Str("state") != "completed") return new(string.Empty, BadgeKind.Neutral);
        var attached = Math.Max(0, task.Int("subtitles_attached"));
        var selected = task.Int("subtitles_selected", -1);
        // A track can succeed on one part and fail on another. Warnings still matter when every track was counted as attached.
        var warnings = Math.Max(task.Int("subtitle_warning_count"), task.Strings("warnings").Count);
        if (warnings > 0 || selected > attached)
            return new(attached > 0 ? $"字幕未全部成功（已上传 {attached} 条）" : "字幕未上传成功", BadgeKind.NeedsCheck);
        if (attached > 0) return new($"字幕已上传 {attached} 条", BadgeKind.Completed);
        return selected == 0 ? new("未附带字幕", BadgeKind.Neutral) : new("字幕上传结果未知", BadgeKind.NeedsCheck);
    }
}

/// <summary>
/// The wording and the decisions of an upload queue row, from the host's task view. Every number may be missing (an older host sends only
/// the percentage and the phase): a missing figure is left out of the line instead of being shown as 0.
/// </summary>
public static class SubmissionTaskText
{
    public const string CreatorCenterUrl = "https://member.bilibili.com/platform/upload-manager/article";

    public static string FormatBytes(long bytes)
    {
        if (bytes < 0) return string.Empty;
        return bytes >= 1L << 30 ? $"{bytes / (double)(1L << 30):0.00} GB"
            : bytes >= 1L << 20 ? $"{bytes / (double)(1L << 20):0.0} MB"
            : bytes >= 1L << 10 ? $"{bytes / 1024.0:0} KB" : $"{bytes} B";
    }

    /// <summary>"2.4 MB/s"; empty for a missing, zero, negative or non-finite speed.</summary>
    public static string FormatSpeed(double? bytesPerSecond) =>
        bytesPerSecond is double speed && double.IsFinite(speed) && speed > 0 ? FormatBytes((long)speed) + "/s" : string.Empty;

    /// <summary>"剩余 3 分 12 秒"; empty for a missing, negative or non-finite time.</summary>
    public static string FormatEta(double? seconds)
    {
        if (seconds is not double value || !double.IsFinite(value) || value < 0) return string.Empty;
        var total = (long)Math.Round(value);
        if (total >= 3600) return $"剩余 {total / 3600} 小时 {total % 3600 / 60} 分";
        if (total >= 60) return $"剩余 {total / 60} 分 {total % 60} 秒";
        return $"剩余 {total} 秒";
    }

    /// <summary>"12.3 MB / 456 MB"; just the sent part when the total is unknown; empty when nothing is known.</summary>
    public static string ByteLine(long? uploaded, long? total)
    {
        if (uploaded is not long sent || sent < 0) return string.Empty;
        return total is long all && all > 0 ? $"{FormatBytes(sent)} / {FormatBytes(all)}" : FormatBytes(sent);
    }

    /// <summary>The share to draw, 0-100, or null when the bar should be the moving one (running and the host has no fraction).</summary>
    public static double? Percent(double? percent, bool indeterminate)
    {
        if (indeterminate) return null;
        return percent is double value && double.IsFinite(value) ? Math.Clamp(value, 0, 100) : null;
    }

    /// <summary>"上传视频 · 42%" (stage, then the share when known).</summary>
    public static string StageLine(string phaseLabel, double? percent, int phaseIndex = 0, int phaseCount = 0)
    {
        var parts = new List<string>();
        if (phaseLabel.Length > 0) parts.Add(phaseIndex > 0 && phaseCount > 0 ? $"{phaseLabel}（{phaseIndex}/{phaseCount}）" : phaseLabel);
        if (percent is double value && double.IsFinite(value)) parts.Add($"{Math.Clamp(value, 0, 100):0}%");
        return string.Join(" · ", parts);
    }

    /// <summary>The line of a running upload: stage and share, bytes, speed, time left. Only what the host reported.</summary>
    public static string ProgressLine(string stageLine, string byteLine, string speed, string eta) =>
        string.Join(" · ", new[] { stageLine, byteLine, speed, eta }.Where(part => part.Length > 0));

    /// <summary>"自制 · 游戏 / 单机游戏 · video.mp4": what the row is about, in one muted line.</summary>
    public static string Subline(int copyright, string tidLabel, string fileName)
    {
        var parts = new List<string>();
        if (copyright == 1) parts.Add("自制");
        else if (copyright == 2) parts.Add("转载");
        if (tidLabel.Length > 0) parts.Add(tidLabel);
        if (fileName.Length > 0) parts.Add(fileName);
        return string.Join(" · ", parts);
    }

    /// <summary>The badge text: the host's label, with the share while the task runs.</summary>
    public static string BadgeText(string stateLabel, string state, double? percent) =>
        state == "running" && percent is double value && double.IsFinite(value) ? $"{stateLabel} {Math.Clamp(value, 0, 100):0}%" : stateLabel;

    /// <summary>Only an https address is ever opened (the host gives the complete address; the page never builds one from a BV number).</summary>
    public static bool IsSafeArchiveUrl(string url) =>
        Uri.TryCreate(url, UriKind.Absolute, out var uri) && uri.Scheme == Uri.UriSchemeHttps && uri.UserInfo.Length == 0 && uri.Host.Length > 0;

    /// <summary>
    /// The one inline command of a row. Running / queued: cancel. Done with an address: open it. A task whose outcome is unknown: the
    /// creator center first (check before anything is repeated). A failed or cancelled one: load it back into the form when the host can
    /// (the user may edit before submitting again), otherwise re-confirm directly.
    /// </summary>
    public static TaskAction Primary(string state, bool needsCheck, bool canCancel, bool canResubmit, bool hasArchiveUrl, bool canLoadBack)
    {
        if (canCancel && state is "queued" or "running") return TaskAction.Cancel;
        if (state == "completed") return hasArchiveUrl ? TaskAction.OpenArchive : TaskAction.None;
        if (needsCheck && state == "failed") return TaskAction.OpenCreatorCenter;
        if (canResubmit && state is "failed" or "cancelled") return canLoadBack ? TaskAction.LoadBack : TaskAction.Resubmit;
        return TaskAction.None;
    }

    /// <summary>The overflow menu, in the order shown: details, the other way to run it again, then remove (always last).</summary>
    public static IReadOnlyList<TaskAction> Menu(string state, bool needsCheck, bool canResubmit, bool canRemove, bool hasArchiveUrl, bool canLoadBack, TaskAction primary, bool hasSuspectedUrl = false)
    {
        var items = new List<TaskAction>();
        if (state is "failed" or "cancelled" or "completed" || needsCheck) items.Add(TaskAction.Details);
        if (hasArchiveUrl && primary != TaskAction.OpenArchive && state == "completed") items.Add(TaskAction.OpenArchive);
        if (canResubmit && state is "failed" or "cancelled")
        {
            if (canLoadBack && primary != TaskAction.LoadBack) items.Add(TaskAction.LoadBack);
            if (primary != TaskAction.Resubmit) items.Add(TaskAction.Resubmit);
        }
        if (needsCheck && state == "failed" && primary != TaskAction.OpenCreatorCenter) items.Add(TaskAction.OpenCreatorCenter);
        if (hasSuspectedUrl && needsCheck && state == "failed") items.Add(TaskAction.OpenSuspected);
        if (canRemove) items.Add(TaskAction.Remove);
        return items;
    }

    public static string ActionText(TaskAction action) => action switch
    {
        TaskAction.OpenArchive => "打开稿件",
        TaskAction.OpenSuspected => "打开疑似稿件",
        TaskAction.OpenCreatorCenter => "打开创作中心",
        TaskAction.LoadBack => "载回表单",
        TaskAction.Resubmit => "重新确认…",
        TaskAction.Cancel => "取消",
        TaskAction.Details => "查看详情…",
        TaskAction.Remove => "移除记录",
        _ => string.Empty,
    };

    /// <summary>The icon name (IconMap) of an action.</summary>
    public static string ActionIcon(TaskAction action) => action switch
    {
        TaskAction.OpenArchive or TaskAction.OpenSuspected or TaskAction.OpenCreatorCenter => "GoTo",
        TaskAction.LoadBack => "Edit",
        TaskAction.Resubmit => "Refresh",
        TaskAction.Cancel => "Cancel",
        TaskAction.Details => "Info",
        TaskAction.Remove => "Remove",
        _ => "More",
    };

    /// <summary>"共 5 项：上传中 1 · 排队 1 · 成功 2 · 待核对 1"; zero counts are left out.</summary>
    public static string QueueSummary(int total, int running, int queued, int completed, int needsCheck, int failed, int cancelled)
    {
        if (total <= 0) return string.Empty;
        var parts = new List<string>();
        void Add(string label, int count) { if (count > 0) parts.Add($"{label} {count}"); }
        Add("上传中", running); Add("排队", queued); Add("成功", completed); Add("待核对", needsCheck); Add("失败", failed); Add("已取消", cancelled);
        return parts.Count == 0 ? $"共 {total} 项" : $"共 {total} 项：{string.Join(" · ", parts)}";
    }

    /// <summary>Tab/pane title with a count: "投稿队列 (3)".</summary>
    public static string WithCount(string title, int count) => count > 0 ? $"{title} ({count})" : title;

    /// <summary>
    /// The save time of a draft: the host's <c>updated_at</c> may be an ISO text or Unix seconds. "保存于 2026-10-31 09:30"; empty when it
    /// cannot be read.
    /// </summary>
    public static string SavedAt(string updatedAt)
    {
        if (string.IsNullOrWhiteSpace(updatedAt)) return string.Empty;
        DateTimeOffset moment;
        if (double.TryParse(updatedAt, NumberStyles.Float, CultureInfo.InvariantCulture, out var seconds) && double.IsFinite(seconds) && seconds > 1e8 && seconds < 1e11)
            moment = DateTimeOffset.FromUnixTimeSeconds((long)seconds);
        else if (!DateTimeOffset.TryParse(updatedAt, CultureInfo.InvariantCulture, DateTimeStyles.AssumeLocal, out moment)) return string.Empty;
        return "保存于 " + moment.ToLocalTime().ToString("yyyy-MM-dd HH:mm", CultureInfo.InvariantCulture);
    }
}

/// <summary>What an entry row (the left pane) shows.</summary>
public static class SubmissionEntryText
{
    public enum Status { None, Busy, Info, Warning }

    public static string Title(string title, string videoName) => title.Trim().Length > 0 ? title : videoName;

    /// <summary>The file name under the title; nothing when the title already is the file name.</summary>
    public static string Subline(string title, string videoName) => title.Trim().Length > 0 ? videoName : string.Empty;

    public static (Status Kind, string Text) StatusOf(bool valid, int issueCount, bool recommending, bool hasSuggestion)
    {
        if (recommending) return (Status.Busy, "正在请求建议");
        if (!valid) return (Status.Warning, issueCount > 0 ? $"待修正 {issueCount} 项" : "待修正");
        if (hasSuggestion) return (Status.Info, "建议已就绪");
        return (Status.None, string.Empty);
    }

    /// <summary>"稿件 (3)".</summary>
    public static string Heading(int count) => SubmissionTaskText.WithCount("稿件", count);
}

/// <summary>The words of the form's command bar and the fields' counters.</summary>
public static class SubmissionFormText
{
    public const string SubmitBusy = "正在校验文件并测试登录…";

    /// <summary>"3 项待修正（涉及 2 个字段）"; empty when valid.</summary>
    public static string IssueSummary(int errorCount, int fieldCount) =>
        errorCount <= 0 ? string.Empty : fieldCount > 0 ? $"{errorCount} 项待修正（涉及 {fieldCount} 个字段）" : $"{errorCount} 项待修正";

    /// <summary>The validation text under the commands: what blocks, or that the entry can be submitted.</summary>
    public static string SubmitState(int errorCount, int warningCount, bool hasEntry)
    {
        if (!hasEntry) return string.Empty;
        if (errorCount > 0) return "暂不能投稿";
        return warningCount > 0 ? $"可以投稿（{warningCount} 条提示）" : "可以投稿";
    }

    public static string TitleCount(int length, int limit) => $"{length}/{limit}" + (length > limit ? "（超出上限）" : string.Empty);

    public static string DescriptionCount(int nonWhitespace, int limit) =>
        $"{nonWhitespace}/{limit}（不含空白）" + (nonWhitespace > limit ? "（超出上限）" : string.Empty);

    public static string TagCount(int count, int limit) => $"{count}/{limit} 个标签" + (limit > 0 && count > limit ? "（超出上限）" : string.Empty);

    /// <summary>Tags from the box text: comma (also the full-width one) separated, trimmed, empty ones dropped, duplicates kept once.</summary>
    public static List<string> ParseTags(string text) =>
        text.Replace('，', ',').Replace('、', ',').Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
            .Distinct(StringComparer.Ordinal).ToList();

    public static string JoinTags(IEnumerable<string> tags) => string.Join(", ", tags);

    /// <summary>The text after removing one tag (the chip's "×").</summary>
    public static string RemoveTag(string text, string tag) => JoinTags(ParseTags(text).Where(t => t != tag));
}

/// <summary>One selectable category of the host's list. <see cref="ParentTid"/> is 0 for a first-level one without children.</summary>
public sealed record CategoryRow(int Tid, string Label, string ParentName, string ChildName, int ParentTid)
{
    /// <summary>The first-level category has no children: it is chosen by itself.</summary>
    public bool Standalone => ChildName.Length == 0;
}

/// <summary>One first-level category and what can be chosen under it.</summary>
public sealed class CategoryGroup
{
    public CategoryGroup(string name, int tid) { Name = name; Tid = tid; }
    public string Name { get; }
    public int Tid { get; }
    public List<CategoryRow> Rows { get; } = new();
    public bool Standalone => Rows.Count == 1 && Rows[0].Standalone;
}

/// <summary>
/// The two-level view of the host's category list. A host that sends <c>parent_name</c> / <c>child_name</c> / <c>parent_tid</c> is used as
/// it is; an older host sends only <c>label</c> ("游戏 / 单机游戏"), which is split at the separator. A row without a parent is a first-level
/// category that is chosen by itself.
/// </summary>
public sealed class CategoryTree
{
    private const string Separator = " / ";
    private readonly List<CategoryGroup> _groups;

    private CategoryTree(List<CategoryGroup> groups) => _groups = groups;

    public IReadOnlyList<CategoryGroup> Groups => _groups;

    public static CategoryTree Empty { get; } = new(new List<CategoryGroup>());

    /// <summary>One host row to a <see cref="CategoryRow"/>; absent optional fields fall back to the label.</summary>
    public static CategoryRow RowFrom(int tid, string name, string label, string? parentName, string? childName, int parentTid)
    {
        var text = label.Length > 0 ? label : name;
        if (!string.IsNullOrEmpty(parentName))
        {
            // The host lists a first-level category without children as its own parent with an empty child name.
            var child = !string.IsNullOrEmpty(childName) ? childName : name == parentName ? string.Empty : name;
            return new CategoryRow(tid, text, parentName, child, parentTid);
        }
        var cut = text.IndexOf(Separator, StringComparison.Ordinal);
        if (cut > 0 && cut + Separator.Length < text.Length)
            return new CategoryRow(tid, text, text[..cut], text[(cut + Separator.Length)..], parentTid);
        return new CategoryRow(tid, text, text, string.Empty, 0);
    }

    public static CategoryTree Build(IEnumerable<CategoryRow> rows)
    {
        var groups = new List<CategoryGroup>();
        foreach (var row in rows)
        {
            var group = groups.FirstOrDefault(g => g.Name == row.ParentName && (row.ParentTid == 0 || g.Tid == 0 || g.Tid == row.ParentTid));
            if (group is null) { group = new CategoryGroup(row.ParentName, row.ParentTid); groups.Add(group); }
            group.Rows.Add(row);
        }
        return new CategoryTree(groups);
    }

    /// <summary>The group and row of a tid, or null when the list does not contain it.</summary>
    public (CategoryGroup Group, CategoryRow Row)? Locate(int tid)
    {
        foreach (var group in _groups)
        {
            var row = group.Rows.FirstOrDefault(r => r.Tid == tid);
            if (row is not null) return (group, row);
        }
        return null;
    }

    /// <summary>
    /// A tree that also contains <paramref name="tid"/> when the list does not (the entry keeps a category the host no longer lists, for
    /// example from a saved draft): it shows as "TID n（当前）" and is never silently replaced.
    /// </summary>
    public CategoryTree WithCurrent(int tid)
    {
        if (tid <= 0 || Locate(tid) is not null) return this;
        var groups = _groups.ToList();
        var group = new CategoryGroup("当前分区", 0);
        group.Rows.Add(new CategoryRow(tid, $"TID {tid}（当前）", "当前分区", string.Empty, 0));
        groups.Insert(0, group);
        return new CategoryTree(groups);
    }

    /// <summary>Rows whose label contains <paramref name="query"/> (case-insensitive, every blank-separated word), at most <paramref name="limit"/>.</summary>
    public IReadOnlyList<CategoryRow> Search(string query, int limit = 30)
    {
        var words = query.Split(' ', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
        if (words.Length == 0) return Array.Empty<CategoryRow>();
        return _groups.SelectMany(g => g.Rows)
            .Where(r => words.All(w => r.Label.Contains(w, StringComparison.OrdinalIgnoreCase)))
            .Take(limit).ToList();
    }
}
