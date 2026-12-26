using System.Text.Json;
using VideoRepublishForge.Contracts;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Turns the two one-off host events that tell the user about an automatic hand-off, <c>speech.handoff</c> (a transcript went to the
/// translation page, or did not) and <c>online.notice</c> (a download went to translation or the speech queue), into a <see cref="NoticeItem"/>
/// for the shell's NoticeHost. The pages no longer show these themselves: the shell may have switched pages by the time the event arrives.
///
/// The host (docs/winui-ui-parity-plan-20261030.md C-H06) adds <c>severity</c> (info|success|warning|error), <c>page</c> (where to look),
/// <c>id</c> (the de-duplication key) and <c>cost</c> (an automatic translation started, which uses the translation API). Every one of them may be
/// missing - an older host, or a field that does not apply - and then the earlier behaviour is the fallback: success when imported, warning
/// otherwise, an id made from the task, no action, no cost sentence. No WinUI type here: the tests project links this file.
/// </summary>
public static class HostNotices
{
    public const string SpeechHandoff = "speech.handoff";
    public const string OnlineNotice = "online.notice";

    /// <summary>Said after the message of a notice whose hand-off started a translation.</summary>
    public const string CostSentence = "该操作会使用翻译 API，可能产生费用。";

    public static bool IsNoticeEvent(string? eventName) => eventName is SpeechHandoff or OnlineNotice;

    /// <summary>The notice for <paramref name="eventName"/>, or null when the event is not a notice or has nothing to say. <paramref name="navigate"/> runs when the user presses the action.</summary>
    public static NoticeItem? FromEvent(string? eventName, JsonElement payload, Action<string>? navigate = null)
    {
        if (!IsNoticeEvent(eventName) || payload.ValueKind != JsonValueKind.Object) return null;
        var online = eventName == OnlineNotice;
        var subject = payload.Str(online ? "title" : "name");
        var message = payload.Str("message");
        if (message.Length == 0 && subject.Length == 0) return null;

        var imported = payload.Bool("imported");
        var severity = ParseSeverity(payload.Str("severity"), imported ? NoticeSeverity.Success : NoticeSeverity.Warning);
        var text = subject.Length > 0 && message.Length > 0 ? $"{subject}：{message}" : subject.Length > 0 ? subject : message;
        if (payload.Bool("cost") && !text.Contains("费用", StringComparison.Ordinal)) text += " " + CostSentence;

        var page = payload.Str("page");
        var actionText = ActionText(page);
        // An automatic page switch (online "navigate") already took the user to the page the notice is about.
        var alreadyThere = online && string.Equals(payload.Str("navigate"), page, StringComparison.Ordinal);
        Action? action = navigate is not null && actionText is not null && !alreadyThere ? () => navigate(page) : null;
        return new NoticeItem(IdOf(eventName!, payload, text), severity, text, online ? "在线视频" : "语音转字幕",
            action is null ? null : actionText, action);
    }

    public static NoticeSeverity ParseSeverity(string? value, NoticeSeverity fallback) => value switch
    {
        "info" => NoticeSeverity.Info,
        "success" => NoticeSeverity.Success,
        "warning" => NoticeSeverity.Warning,
        "error" => NoticeSeverity.Error,
        _ => fallback,
    };

    /// <summary>The label of the "go to" button for a page name the host gave, null for none (or a page the shell does not have).</summary>
    public static string? ActionText(string? page) => page switch
    {
        "translation" => "打开翻译页",
        "speech" => "打开语音页",
        "online" => "打开在线视频页",
        "submission" => "打开投稿页",
        _ => null,
    };

    private static string IdOf(string eventName, JsonElement payload, string text)
    {
        var id = payload.Str("id");
        if (id.Length > 0) return id;
        var key = payload.Str(eventName == OnlineNotice ? "task_id" : "item_id");
        // Without any key the text itself identifies it: the same sentence twice is one notice.
        return $"{eventName}:{(key.Length > 0 ? key : text)}";
    }
}
