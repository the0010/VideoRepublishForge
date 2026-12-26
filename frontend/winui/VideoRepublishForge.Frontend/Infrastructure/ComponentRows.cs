using System.Text.Json;
using VideoRepublishForge.Contracts;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>How a component row looks: the host's <c>severity</c> (older hosts do not send it, so the page works it out the same way).</summary>
public enum ComponentSeverity { Ok, Info, Warn, Error }

/// <summary>The one main button of a component row.</summary>
public enum RowPrimary { None, Check, RetryCheck, Install, Cancel }

/// <summary>
/// What the host reports about one component, as plain values (parsed from the host's <c>components.state</c> / <c>components.changed</c> item).
/// No WinUI type: the tests project links this file together with <see cref="ComponentRows"/>.
/// </summary>
public sealed record ComponentFacts
{
    public string Id { get; init; } = string.Empty;
    public string Name { get; init; } = string.Empty;
    public string Description { get; init; } = string.Empty;
    public string Status { get; init; } = string.Empty;
    public string Summary { get; init; } = string.Empty;
    public string Badge { get; init; } = string.Empty;
    public string Phase { get; init; } = string.Empty;
    public string PrimaryAction { get; init; } = string.Empty;
    public string Health { get; init; } = string.Empty;
    public string Resolution { get; init; } = string.Empty;
    public string Disposition { get; init; } = string.Empty;
    public string Source { get; init; } = string.Empty;
    public string CandidateSource { get; init; } = string.Empty;
    public string InstalledVersion { get; init; } = string.Empty;
    public string AvailableVersion { get; init; } = string.Empty;
    public string RequestedVersion { get; init; } = string.Empty;
    public string Error { get; init; } = string.Empty;
    public string ConsentError { get; init; } = string.Empty;
    public string HostSeverity { get; init; } = string.Empty;
    public bool Busy { get; init; }
    public bool Resolving { get; init; }
    public bool AwaitingConsent { get; init; }
    public bool CanFallback { get; init; }
    public bool Cancellable { get; init; }
    public bool ImportEnabled { get; init; }
    public bool HasPath { get; init; }
    public bool HasLinks { get; init; }
    public bool ShowProgress { get; init; }
    public bool Indeterminate { get; init; }
    public double Progress { get; init; }
    public double SpeedBps { get; init; }
    public double? EtaSeconds { get; init; }
    public double LastCheckedAt { get; init; }

    public static ComponentFacts From(JsonElement v) => new()
    {
        Id = v.Str("component_id"), Name = v.Str("name"), Description = v.Str("description"), Status = v.Str("status"),
        Summary = v.Str("summary"), Badge = v.Str("badge"), Phase = v.Str("phase"), PrimaryAction = v.Str("primary_action"),
        Health = v.Str("health"), Resolution = v.Str("resolution"), Disposition = v.Str("disposition"), Source = v.Str("source"),
        CandidateSource = v.Str("candidate_source"), InstalledVersion = v.Str("installed_version"),
        AvailableVersion = v.Str("available_version"), RequestedVersion = v.Str("requested_version"), Error = v.Str("error"),
        ConsentError = v.Str("consent_error"), HostSeverity = v.Str("severity"),
        Busy = v.Bool("busy"), Resolving = v.Bool("resolving"), AwaitingConsent = v.Bool("awaiting_consent"),
        CanFallback = v.Bool("can_fallback"), Cancellable = v.Bool("cancellable"), ImportEnabled = v.Bool("import_enabled"),
        HasPath = v.Str("path").Length > 0, HasLinks = v.Bool("has_links"), ShowProgress = v.Bool("show_progress"),
        Indeterminate = v.Bool("indeterminate"),
        Progress = v.TryGet("progress", out var progress) && progress.ValueKind == JsonValueKind.Number ? progress.GetDouble() : 0,
        SpeedBps = v.Num("speed_bps"),
        EtaSeconds = v.TryGet("eta_seconds", out var eta) && eta.ValueKind == JsonValueKind.Number ? eta.GetDouble() : null,
        LastCheckedAt = v.Num("last_checked_at"),
    };
}

/// <summary>What one row shows and offers; the row control only draws it.</summary>
public sealed record ComponentRowPlan(
    RowPrimary Primary, string PrimaryLabel, bool PrimaryEnabled, bool PrimaryAccent,
    bool ShowConsentBanner, bool ShowFallback,
    bool ImportEnabled, string ImportTip, bool ShowFolder, bool VersionsEnabled,
    ComponentSeverity Severity, BadgeKind Badge, string BadgeText);

/// <summary>
/// The rules of the component page's rows as plain functions (D section 3.2), arranged like the Qt card (gui/components/component_update_card.py): ONE main button
/// (install / update / repair / "install selected version" when it can install, "取消" while it is cancellable, "重试检查" after a failure, "检查更新" otherwise),
/// and beside it the three buttons Qt has - "导入" (always shown, usable once a check delivered trusted file digests), "打开组件目录" (when the component has a path)
/// and "查看组件详情" (always); there is no menu. An official source that failed shows the consent banner with its three buttons side by side instead of a main button;
/// the status is a badge (text + glyph + colour).
/// </summary>
public static class ComponentRows
{
    private static readonly HashSet<string> InstallActions = new(StringComparer.Ordinal) { "install", "update", "repair", "install_managed_copy" };

    public static ComponentSeverity ParseSeverity(string? text) => text switch
    {
        "ok" => ComponentSeverity.Ok,
        "info" => ComponentSeverity.Info,
        "warn" => ComponentSeverity.Warn,
        "error" => ComponentSeverity.Error,
        _ => ComponentSeverity.Info,
    };

    /// <summary>The host's severity; when an older host sends none, the same decision from the other fields (mirrors the host).</summary>
    public static ComponentSeverity SeverityOf(ComponentFacts f)
    {
        if (f.HostSeverity is "ok" or "info" or "warn" or "error") return ParseSeverity(f.HostSeverity);
        if (f.AwaitingConsent) return ComponentSeverity.Warn;
        if (f.Phase == "failed" || f.Error.Length > 0 || f.Health == "invalid") return ComponentSeverity.Error;
        if (f.Busy || f.Resolving) return ComponentSeverity.Info;
        if (f.Disposition is "repair_needed" or "update_available") return ComponentSeverity.Warn;
        if (f.Resolution.Length == 0 || f.Disposition == "missing" || f.Resolution == "missing" || f.Health == "missing") return ComponentSeverity.Info;
        return ComponentSeverity.Ok;
    }

    public static BadgeKind BadgeFor(ComponentSeverity severity, bool busy) => severity switch
    {
        ComponentSeverity.Ok => BadgeKind.Completed,
        ComponentSeverity.Warn => BadgeKind.Paused,
        ComponentSeverity.Error => BadgeKind.Failed,
        _ => busy ? BadgeKind.Running : BadgeKind.Neutral,
    };

    /// <summary>The host's badge text (for example "已是最新"); without one, a short word for the situation.</summary>
    public static string BadgeText(ComponentFacts f, ComponentSeverity severity)
    {
        if (f.Badge.Length > 0) return f.Badge;
        if (f.AwaitingConsent) return "需要选择来源";
        if (f.Busy) return "处理中";
        return severity switch
        {
            ComponentSeverity.Ok => "可用",
            ComponentSeverity.Warn => "需要处理",
            ComponentSeverity.Error => "出错",
            _ => f.Resolving || f.Resolution.Length == 0 ? "检查中…" : "未安装",
        };
    }

    public static string InstallLabel(ComponentFacts f) =>
        f.RequestedVersion.Length > 0 ? "安装所选版本"
        : f.PrimaryAction switch { "update" => "更新", "repair" => "修复", "install_managed_copy" => "安装托管副本", _ => "安装" };

    public static ComponentRowPlan Plan(ComponentFacts f, bool connected)
    {
        var severity = SeverityOf(f);
        var ready = f.Phase == "ready";
        var canInstall = ready && InstallActions.Contains(f.PrimaryAction);
        var idle = !f.Busy && !f.AwaitingConsent;
        RowPrimary primary;
        string label;
        var enabled = connected;
        var accent = false;
        if (f.AwaitingConsent)
        {
            primary = RowPrimary.None;
            label = string.Empty;
        }
        else if (f.Cancellable)
        {
            primary = RowPrimary.Cancel;
            label = "取消";
        }
        else if (f.Busy)
        {
            primary = RowPrimary.Check;
            label = "处理中…";
            enabled = false;
        }
        else if (canInstall)
        {
            primary = RowPrimary.Install;
            label = InstallLabel(f);
            accent = true;
        }
        else if (f.Phase is "failed" or "cancelled")
        {
            primary = RowPrimary.RetryCheck;
            label = "重试检查";
        }
        else
        {
            primary = RowPrimary.Check;
            label = "检查更新";
        }
        var canImport = f.ImportEnabled && ready;
        return new ComponentRowPlan(
            primary, label, enabled, accent,
            ShowConsentBanner: f.AwaitingConsent, ShowFallback: f.AwaitingConsent && f.CanFallback,
            ImportEnabled: connected && idle && canImport,
            ImportTip: canImport ? "导入已检查的离线制品" : "先检查组件以取得可信的文件摘要和大小，之后才能验证并导入离线制品。",
            ShowFolder: f.HasPath, VersionsEnabled: connected && idle,
            severity, BadgeFor(severity, f.Busy), BadgeText(f, severity));
    }

    /// <summary>"已安装 x · 可用 y · 当前来源：…" (the first line under the name).</summary>
    public static string VersionLine(ComponentFacts f)
    {
        var parts = new List<string>();
        if (f.InstalledVersion.Length > 0) parts.Add($"已安装 {f.InstalledVersion}");
        if (f.AvailableVersion.Length > 0) parts.Add($"可用 {f.AvailableVersion}");
        if (f.Source.Length > 0) parts.Add($"当前来源：{f.Source}");
        if (f.CandidateSource.Length > 0 && f.Phase != "idle") parts.Add($"候选来源：{f.CandidateSource}");
        if (f.RequestedVersion.Length > 0) parts.Add($"所选版本 {f.RequestedVersion}");
        return string.Join(" · ", parts);
    }

    /// <summary>The second line: the host's summary, the failure of an official source or the error, and speed / remaining time while it transfers.</summary>
    public static string SummaryLine(ComponentFacts f)
    {
        var parts = new List<string>();
        if (f.Summary.Length > 0 && f.Summary != f.Status) parts.Add(f.Summary);
        if (f.AwaitingConsent && f.ConsentError.Length > 0) { /* the banner says it */ }
        else if (f.Error.Length > 0) parts.Add("错误：" + f.Error);
        if (f.SpeedBps > 0)
            parts.Add($"{FormatBytes((long)f.SpeedBps)}/s" + (f.EtaSeconds is { } eta ? $" · 约剩 {eta:0} 秒" : string.Empty));
        return string.Join(" · ", parts);
    }

    /// <summary>When it was last looked at: "尚未检查" or "上次检查 10-31 09:15" (<paramref name="zone"/> defaults to the local time zone).</summary>
    public static string CheckedText(double epochSeconds, TimeZoneInfo? zone = null)
    {
        if (epochSeconds <= 0) return "尚未检查";
        var time = TimeZoneInfo.ConvertTime(DateTimeOffset.FromUnixTimeSeconds((long)epochSeconds), zone ?? TimeZoneInfo.Local);
        return "上次检查 " + time.ToString("MM-dd HH:mm");
    }

    public static string FormatBytes(long bytes) =>
        bytes >= 1L << 30 ? $"{bytes / (double)(1L << 30):0.0} GB" : bytes >= 1L << 20 ? $"{bytes / (double)(1L << 20):0.0} MB" : $"{bytes / 1024.0:0} KB";

    /// <summary>The line icon of a component (the Qt page's mapping; a model or dictionary takes its family's icon).</summary>
    public static LineIconKind IconFor(string id)
    {
        if (id.StartsWith("whisper-model:", StringComparison.Ordinal) || id.StartsWith("speech-model:", StringComparison.Ordinal)) return LineIconKind.Wave;
        if (id.StartsWith("speech-runtime:", StringComparison.Ordinal)) return LineIconKind.Download;
        if (id.StartsWith("hunspell:", StringComparison.Ordinal)) return LineIconKind.Book;
        return id switch
        {
            "yt-dlp" => LineIconKind.Download,
            "ffmpeg" => LineIconKind.Film,
            "deno" => LineIconKind.Code,
            "pot-provider" => LineIconKind.Link,
            "whisper-cpu" => LineIconKind.Microphone,
            "whisper-cuda" => LineIconKind.Chip,
            "whisper-vad:silero" => LineIconKind.Wave,
            _ => LineIconKind.Package,
        };
    }

    /// <summary>
    /// The entries a selector search shows: everything while <paramref name="query"/> is empty, otherwise the entries whose name, id or description
    /// contains every word of the query (case-insensitive), in the host's order, at most <paramref name="limit"/>.
    /// </summary>
    public static List<ComponentFacts> Filter(IEnumerable<ComponentFacts> items, string? query, int limit = 60)
    {
        var words = (query ?? string.Empty).Split(' ', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
        var matches = items.Where(item => words.All(word =>
            item.Name.Contains(word, StringComparison.OrdinalIgnoreCase)
            || item.Id.Contains(word, StringComparison.OrdinalIgnoreCase)
            || item.Description.Contains(word, StringComparison.OrdinalIgnoreCase)));
        return matches.Take(limit).ToList();
    }

    /// <summary>"已安装 3 / 12" for a selector group (a component counts as installed when its files are healthy).</summary>
    public static string InstalledSummary(IReadOnlyCollection<ComponentFacts> items) =>
        $"已安装 {items.Count(item => item.Health == "available" || item.InstalledVersion.Length > 0)} / {items.Count}";
}
