using System.Text.Json;

namespace VideoRepublishForge.Contracts;

/// <summary>
/// Tolerant readers for host payloads. A missing field yields the default instead of throwing, so a
/// newer host that adds fields (or an older one that lacks them) never crashes a page.
/// The host owns all business state; these helpers only read it.
/// </summary>
public static class HostJson
{
    public static bool TryGet(this JsonElement element, string name, out JsonElement value)
    {
        value = default;
        return element.ValueKind == JsonValueKind.Object && element.TryGetProperty(name, out value)
            && value.ValueKind != JsonValueKind.Null;
    }

    public static string Str(this JsonElement element, string name, string fallback = "") =>
        element.TryGet(name, out var value) && value.ValueKind == JsonValueKind.String ? value.GetString() ?? fallback : fallback;

    public static long Int(this JsonElement element, string name, long fallback = 0) =>
        element.TryGet(name, out var value) && value.ValueKind == JsonValueKind.Number && value.TryGetInt64(out var number) ? number : fallback;

    public static double Num(this JsonElement element, string name, double fallback = 0) =>
        element.TryGet(name, out var value) && value.ValueKind == JsonValueKind.Number && value.TryGetDouble(out var number) ? number : fallback;

    public static bool Bool(this JsonElement element, string name, bool fallback = false) =>
        element.TryGet(name, out var value) && value.ValueKind is JsonValueKind.True or JsonValueKind.False ? value.GetBoolean() : fallback;

    public static JsonElement Obj(this JsonElement element, string name) =>
        element.TryGet(name, out var value) && value.ValueKind == JsonValueKind.Object ? value : default;

    public static IReadOnlyList<JsonElement> Items(this JsonElement element, string name) =>
        element.TryGet(name, out var value) && value.ValueKind == JsonValueKind.Array
            ? value.EnumerateArray().ToList() : Array.Empty<JsonElement>();

    public static IReadOnlyList<string> Strings(this JsonElement element, string name) =>
        element.Items(name).Where(item => item.ValueKind == JsonValueKind.String).Select(item => item.GetString()!).ToList();

    /// <summary>Outcome of a command that may first need a one-use user decision.</summary>
    public static bool NeedsDecision(this JsonElement result) => result.Str("status") == "needs_decision";

    /// <summary>User-facing wording for common host error codes; falls back to the host's own message.</summary>
    public static string Describe(Exception error) => error switch
    {
        BridgeProtocolException { Code: "api_not_configured" } e => e.Message,
        BridgeProtocolException { Code: "revision_conflict" } e => e.Message,
        BridgeProtocolException e => e.Message,
        TimeoutException => "后台服务没有及时响应，已停用后续操作。请保留输入并重新启动核对结果。",
        IOException e => e.Message,
        _ => error.Message,
    };
}
