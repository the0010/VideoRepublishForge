namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// The wording of the speech and online-video workspaces that depends on numbers: what a start button covers, how many rows are
/// selected, how far a batch has come. Plain functions without any WinUI type (the tests project links this file as it is).
/// A batch command always says its scope, so the user never has to guess which rows a click reaches (docs/ui-design-guide.md).
/// </summary>
public static class QueueText
{
    /// <summary>
    /// The start button of the speech page: "开始转录（选中 2 个）" when rows are selected, "开始转录（全部 5 个）" when none is, and the bare verb
    /// when nothing can be started. <paramref name="pairs"/> is the text-alignment list ("生成字幕（选中 1 组）").
    /// </summary>
    public static string SpeechStart(int selectedStartable, int allStartable, bool pairs = false)
    {
        var verb = pairs ? "生成字幕" : "开始转录";
        var unit = pairs ? "组" : "个";
        if (selectedStartable > 0) return $"{verb}（选中 {selectedStartable} {unit}）";
        if (allStartable > 0) return $"{verb}（全部 {allStartable} {unit}）";
        return verb;
    }

    /// <summary>"已选 3 项（可暂停 2 项）": how many rows are selected and how many of them the command can reach. Empty without a selection.</summary>
    public static string SelectionScope(int selected, int reachable, string verb) =>
        selected <= 0 ? string.Empty : $"已选 {selected} 项（可{verb} {Math.Max(0, Math.Min(reachable, selected))} 项）";

    /// <summary>The tab title of the download queue: "下载队列 (3)".</summary>
    public static string QueueTab(int total) => total > 0 ? $"下载队列 ({total})" : "下载队列";

    /// <summary>"已解析 3 / 8" while a batch of links is being parsed; empty when nothing is.</summary>
    public static string ParseBatch(int done, int total) => total <= 0 ? string.Empty : $"已解析 {Math.Min(done, total)} / {total}";

    /// <summary>The batch's share in percent for a progress line, or null (indeterminate) while the total is unknown.</summary>
    public static double? Percent(int done, int total) => total <= 0 ? null : Math.Clamp(done * 100.0 / total, 0, 100);

    /// <summary>One line of the speech queue: counts of what is running, done and failed. Used when the host sends no summary of its own.</summary>
    public static string RunSummary(bool stopping, bool align, int done, int active, int waiting, int failed)
    {
        if (stopping) return "正在停止…（等待转录进程退出并释放组件）";
        return $"{(align ? "生成字幕" : "转录中")}：完成 {done}，进行中 {active}，等待 {waiting}，失败 {failed}";
    }

    /// <summary>The configuration line next to the parameter pane's button: "Whisper.cpp · SRT · 自动语言 · 并行 2".</summary>
    public static string ConfigSummary(string engine, string format, string language, int? parallel)
    {
        var parts = new List<string>();
        if (engine.Length > 0) parts.Add(engine);
        if (format.Length > 0) parts.Add(format.ToUpperInvariant());
        parts.Add(language.Length == 0 || language == "auto" ? "自动语言" : language);
        if (parallel is int count && count > 0) parts.Add($"并行 {count}");
        return string.Join(" · ", parts);
    }

    /// <summary>The list-head text of the parse results: "解析结果 3 项".</summary>
    public static string ResultsHead(int count) => count <= 0 ? "解析结果" : $"解析结果（{count}）";
}
