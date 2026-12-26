using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.ViewModels;

/// <summary>How serious a preflight check is; the order is the order the list shows them in (the worst first).</summary>
public enum PreflightSeverity { Error, Warning, Info, Ok }

/// <summary>The one action a queue row offers inline, apart from its overflow menu.</summary>
public enum RowAction { None, Pause, Resume, Retry }

/// <summary>
/// What a speech queue row shows, derived from the host's item and without any WinUI type (the tests project links this file as it is).
/// A row is: name, a state badge (text + glyph + colour), ONE sub-line, a thin progress bar while it runs, and for a failure its reason on
/// its own line with the next step ("前往组件页") when the host names one. Long paths are shortened in the middle: the file name and the
/// folder's end are what tell two files apart.
/// </summary>
public static class SpeechRows
{
    public static bool IsActive(string state) => state is "preflight" or "running";

    /// <summary>The badge's text: the state, with the percentage while a running item reports one ("转录中 40%").</summary>
    public static string BadgeText(string stateLabel, string state, int? progress) =>
        IsActive(state) && progress is int percent ? $"{stateLabel} {Math.Clamp(percent, 0, 100)}%" : stateLabel;

    public static bool ShowProgress(string state) => IsActive(state);

    /// <summary>A bar without a known fraction (a stage the host cannot measure) is the moving one.</summary>
    public static bool Indeterminate(string state, bool hasProgress) => IsActive(state) && !hasProgress;

    /// <summary>
    /// The row's single sub-line: the running step; the output file of a finished item (with the reason the hand-off stopped, if any); for a
    /// waiting or stopped item where it comes from. A failure has no sub-line here: its reason is shown in full below the name.
    /// </summary>
    public static string Subline(string kind, string state, string stage, string detail, string textLabel, string warning, string handoff,
        string path, string outputPath, bool watched)
    {
        string line;
        if (IsActive(state)) line = stage.Length > 0 ? stage : detail;
        else if (state == "done")
        {
            line = outputPath.Length > 0 ? "输出：" + System.IO.Path.GetFileName(outputPath) : string.Empty;
            var extra = warning.Length > 0 ? warning : handoff;
            if (extra.Length > 0) line = line.Length > 0 ? $"{line} · {extra}" : extra;
        }
        else if (state == "failed") line = string.Empty;
        else
        {
            var origin = kind == "align" && textLabel.Length > 0 ? $"文本：{textLabel}" : kind == "direct" ? "直接输出" : ParentFolder(path, 36);
            line = origin;
        }
        if (watched && line.Length > 0) line += " · 监听导入";
        else if (watched) line = "监听导入";
        return line;
    }

    /// <summary>The whole text of a row (the tool tip and the screen reader): nothing shortened, nothing left out.</summary>
    public static string FullText(string name, string path, string stateLabel, string stage, string detail, string warning, string handoff, string outputPath)
    {
        var parts = new List<string> { $"{name}（{stateLabel}）", path };
        foreach (var text in new[] { stage, detail, warning, handoff, outputPath })
            if (text.Length > 0 && !parts.Contains(text)) parts.Add(text);
        return string.Join("\n", parts.Where(part => part.Length > 0));
    }

    /// <summary>The reason of a failed item, in full; empty for every other state.</summary>
    public static string FailureReason(string state, string detail) => state == "failed" ? detail : string.Empty;

    /// <summary>"前往组件页" is offered on a failed row when the host says the failure is a missing component, model or runtime.</summary>
    public static bool ShowComponentsAction(string state, string action, string errorCode) =>
        state == "failed" && (action == "components" || errorCode == "components_missing");

    /// <summary>The folder part of a path, shortened in the middle to about <paramref name="max"/> characters.</summary>
    public static string ParentFolder(string path, int max)
    {
        var folder = System.IO.Path.GetDirectoryName(path) ?? string.Empty;
        return MiddleEllipsis(folder, max);
    }

    /// <summary>"D:\video\long\folder\name" to "D:\video…folder\name": the start and the end stay, the middle becomes an ellipsis.</summary>
    public static string MiddleEllipsis(string text, int max)
    {
        if (max < 5 || text.Length <= max) return text;
        var keepEnd = (max - 1) * 3 / 5;
        var keepStart = max - 1 - keepEnd;
        return text[..keepStart] + "…" + text[^keepEnd..];
    }

    /// <summary>Failed first, then warnings, notes and the passed checks (a stable sort keeps the host's order inside a group).</summary>
    public static PreflightSeverity Severity(string severity, bool ok) => severity switch
    {
        "ok" => PreflightSeverity.Ok,
        "info" => PreflightSeverity.Info,
        "warning" => PreflightSeverity.Warning,
        "error" => PreflightSeverity.Error,
        _ => ok ? PreflightSeverity.Ok : PreflightSeverity.Error,
    };

    public static BadgeKind PreflightBadge(PreflightSeverity severity) => severity switch
    {
        PreflightSeverity.Error => BadgeKind.Failed,
        PreflightSeverity.Warning => BadgeKind.Paused,
        PreflightSeverity.Info => BadgeKind.Neutral,
        _ => BadgeKind.Completed,
    };

    public static string PreflightLabel(PreflightSeverity severity) => severity switch
    {
        PreflightSeverity.Error => "未通过",
        PreflightSeverity.Warning => "注意",
        PreflightSeverity.Info => "提示",
        _ => "通过",
    };

    /// <summary>"通过 3 · 注意 1 · 未通过 1" (a group with no check is left out).</summary>
    public static string PreflightSummary(IEnumerable<PreflightSeverity> severities)
    {
        var counts = severities.GroupBy(severity => severity).ToDictionary(group => group.Key, group => group.Count());
        var parts = new List<string>();
        foreach (var severity in new[] { PreflightSeverity.Ok, PreflightSeverity.Info, PreflightSeverity.Warning, PreflightSeverity.Error })
            if (counts.TryGetValue(severity, out var count)) parts.Add($"{PreflightLabel(severity)} {count}");
        return string.Join(" · ", parts);
    }
}

/// <summary>What a download queue row shows, derived from the host's task (no WinUI type; the tests project links this file as it is).</summary>
public static class OnlineRows
{
    /// <summary>The inline action of a row by what the host allows: continue a paused one, pause a running one, retry a stopped or failed one.</summary>
    public static RowAction Primary(bool canPause, bool canResume, bool canRetry) =>
        canResume ? RowAction.Resume : canPause ? RowAction.Pause : canRetry ? RowAction.Retry : RowAction.None;

    public static string PrimaryText(RowAction action) => action switch
    {
        RowAction.Pause => "暂停", RowAction.Resume => "继续", RowAction.Retry => "重试", _ => string.Empty,
    };

    /// <summary>The icon name (<see cref="IconMap"/>) of the inline action.</summary>
    public static string PrimaryIcon(RowAction action) => action switch
    {
        RowAction.Pause => "Pause", RowAction.Resume => "Play", RowAction.Retry => "Refresh", _ => "Play",
    };

    /// <summary>Speed and the time left are the figures a user watches, so they are a line of their own in body size: "2.31 MiB/s · 剩余 3 分 20 秒".</summary>
    public static string SpeedLine(string speed, string eta, string summary)
    {
        var parts = new List<string>();
        if (speed.Length > 0) parts.Add(speed);
        if (eta.Length > 0) parts.Add("剩余 " + eta);
        return parts.Count > 0 ? string.Join(" · ", parts) : summary;
    }

    /// <summary>The bar stays after a stop or a failure when the host knows how far it came; a finished download shows none.</summary>
    public static bool ShowProgress(string state, bool hasPercent) => state switch
    {
        "running" or "paused" or "queued" => true,
        "suspended" or "failed" or "cancelled" => hasPercent,
        _ => false,
    };

    public static bool ProgressPaused(string state) => state is "paused" or "suspended";
    public static bool ProgressError(string state) => state == "failed";

    /// <summary>The lines under a row: the summary, the error and the hand-off note, then what is kept for resuming.</summary>
    public static string Detail(string state, string summary, string error, string note, string resumable, bool needsReparse)
    {
        var parts = new List<string>();
        foreach (var text in new[] { summary, error, note })
            if (text.Length > 0 && !parts.Contains(text)) parts.Add(text);
        if (resumable.Length > 0 && state is "suspended" or "failed" or "cancelled") parts.Add($"已保留 {resumable}，可续传");
        if (needsReparse && state is "suspended" or "failed") parts.Add("继续前会重新解析链接");
        return string.Join("\n", parts);
    }

    /// <summary>The words of a recovery action, as a button or a menu item.</summary>
    public static string RecoveryText(string action) => action switch
    {
        "retry_without_cookies" => "不用 Cookie 重试",
        "refresh_cookies" => "刷新 Cookie",
        "reparse" => "重新解析",
        _ => action,
    };

    /// <summary>Whether a recovery action a failed task or parse offers is one this page knows how to run.</summary>
    public static bool IsKnownRecovery(string action) => action is "retry_without_cookies" or "refresh_cookies" or "reparse";

    /// <summary>The state filter's entries with their counts: "下载中 (2)". A count of 0 is shown as plain text.</summary>
    public static string FilterLabel(string label, int count) => count > 0 ? $"{label} ({count})" : label;

    /// <summary>The count of one filter in the host's per-state counts ("paused" also covers the stopped, resumable ones).</summary>
    public static int FilterCount(string filter, IReadOnlyDictionary<string, int> counts)
    {
        int Get(string key) => counts.TryGetValue(key, out var value) ? value : 0;
        return filter switch
        {
            "all" => counts.Values.Sum(),
            "paused" => Get("paused") + Get("suspended"),
            _ => Get(filter),
        };
    }
}
