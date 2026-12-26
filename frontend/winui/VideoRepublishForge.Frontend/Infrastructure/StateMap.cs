namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>The look of a status badge. Five of them are the Qt task state colours (neutral / running / paused / completed / failed).</summary>
public enum BadgeKind { Neutral, Running, Paused, Completed, Failed, NeedsCheck }

/// <summary>
/// Which badge a host state shows, and the glyph / accessibility text of each badge. No WinUI type here: the tests project links this
/// file. A badge is always text + glyph + colour, never colour alone (docs/ui-design-guide.md, "Status, errors and accessibility").
/// The host owns every state; an unknown state falls back to Neutral so a new host state never breaks the page.
/// </summary>
public static class StateMap
{
    /// <summary>Speech queue: waiting, preflight (checking components), running, done, failed, stopped.</summary>
    public static BadgeKind ForSpeech(string? state) => Normalize(state) switch
    {
        "waiting" => BadgeKind.Neutral,
        "preflight" or "running" or "stopping" => BadgeKind.Running,
        "done" => BadgeKind.Completed,
        "failed" => BadgeKind.Failed,
        "stopped" => BadgeKind.Paused,
        _ => BadgeKind.Neutral,
    };

    /// <summary>Download queue: queued, running, paused, suspended (stopped, resumable), completed, failed, cancelled.</summary>
    public static BadgeKind ForOnline(string? state) => Normalize(state) switch
    {
        "queued" => BadgeKind.Neutral,
        "running" => BadgeKind.Running,
        "paused" or "suspended" => BadgeKind.Paused,
        "completed" => BadgeKind.Completed,
        "failed" => BadgeKind.Failed,
        "cancelled" => BadgeKind.Neutral,
        _ => BadgeKind.Neutral,
    };

    /// <summary>
    /// Upload queue: queued, running, completed, failed, cancelled. A failed task whose outcome is unknown ("needs check": the site may
    /// already have the video) is its own badge, so it is not mistaken for a plain failure that is safe to repeat.
    /// </summary>
    public static BadgeKind ForSubmission(string? state, bool needsCheck = false)
    {
        var kind = Normalize(state) switch
        {
            "queued" => BadgeKind.Neutral,
            "running" => BadgeKind.Running,
            "completed" => BadgeKind.Completed,
            "failed" => BadgeKind.Failed,
            "cancelled" => BadgeKind.Neutral,
            _ => BadgeKind.Neutral,
        };
        return needsCheck && kind == BadgeKind.Failed ? BadgeKind.NeedsCheck : kind;
    }

    /// <summary>Translation task / document run state.</summary>
    public static BadgeKind ForTranslation(string? state) => Normalize(state) switch
    {
        "running" or "stopping" => BadgeKind.Running,
        "paused" or "stopped" or "resumable" => BadgeKind.Paused,
        "completed" or "done" => BadgeKind.Completed,
        "failed" or "error" => BadgeKind.Failed,
        _ => BadgeKind.Neutral,
    };

    /// <summary>Segoe Fluent Icons / MDL2 glyph (a one-character string) of the badge, from <see cref="IconMap"/>.</summary>
    public static string Glyph(BadgeKind kind) => IconMap.Glyph(kind switch
    {
        BadgeKind.Neutral => "StatusNeutral",
        BadgeKind.Running => "StatusRunning",
        BadgeKind.Paused => "StatusPaused",
        BadgeKind.Completed => "StatusCompleted",
        BadgeKind.Failed => "StatusFailed",
        BadgeKind.NeedsCheck => "StatusNeedsCheck",
        _ => "StatusNeutral",
    });

    /// <summary>Readable kind name for a badge that has no text of its own.</summary>
    public static string DefaultText(BadgeKind kind) => kind switch
    {
        BadgeKind.Neutral => "等待",
        BadgeKind.Running => "进行中",
        BadgeKind.Paused => "已暂停",
        BadgeKind.Completed => "已完成",
        BadgeKind.Failed => "失败",
        BadgeKind.NeedsCheck => "待核对",
        _ => string.Empty,
    };

    /// <summary>Accessibility name, same wording as the Qt badge: "状态：…".</summary>
    public static string AutomationName(string text) => "状态：" + text;

    private static string Normalize(string? state) => (state ?? string.Empty).Trim().ToLowerInvariant();
}
