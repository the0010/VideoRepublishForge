using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Text.Encodings.Web;
using System.Text.Json.Serialization;

namespace VideoRepublishForge.Contracts;

public sealed class BridgeProtocolException(string code, string message, IReadOnlyList<string>? actions = null) : Exception(message)
{
    public string Code { get; } = code;

    /// <summary>The follow-up actions the host listed with the error (it keeps them in the error's fixed "actions" member).</summary>
    public IReadOnlyList<string> Actions { get; } = actions ?? Array.Empty<string>();

    /// <summary>
    /// The setting the error is about: the host adds the action <c>field:&lt;key&gt;</c> to a rejected setting, so a page can mark that field.
    /// Null for an error that names none (and for an older host).
    /// </summary>
    public string? Field
    {
        get
        {
            const string prefix = "field:";
            var action = Actions.LastOrDefault(item => item.StartsWith(prefix, StringComparison.Ordinal));
            return action is null || action.Length == prefix.Length ? null : action[prefix.Length..];
        }
    }
}

/// <summary>Transport contract shared by the window and non-window tests. Lengths are UTF-8 bytes.</summary>
public static class BridgeProtocol
{
    public const int Major = 1;
    public const int Minor = 0;
    public const int MaxFrameBytes = 1024 * 1024;
    private static readonly UTF8Encoding StrictUtf8 = new(false, true);
    private static readonly JsonSerializerOptions JsonOptions = CreateJsonOptions();
    private static readonly Regex Identity = new("^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\\z", RegexOptions.CultureInvariant);
    private static readonly Regex Method = new("^[a-z][a-z0-9_.]{0,127}\\z", RegexOptions.CultureInvariant);

    public static JsonElement Message(string type, string sessionId, object payload,
        string? requestId = null, string? method = null, string? operationId = null)
    {
        var message = new Dictionary<string, object?>
        {
            ["type"] = type, ["protocol_major"] = Major, ["protocol_minor"] = Minor,
            ["session_id"] = sessionId, ["payload"] = payload,
        };
        if (requestId is not null) message["request_id"] = requestId;
        if (method is not null) message["method"] = method;
        if (operationId is not null) message["operation_id"] = operationId;
        return JsonSerializer.SerializeToElement(message, JsonOptions);
    }

    public static byte[] Encode(JsonElement message)
    {
        Validate(message);
        var bytes = JsonSerializer.SerializeToUtf8Bytes(message, JsonOptions);
        if (bytes.Length > MaxFrameBytes) throw Error("frame_too_large", "Message exceeds the frame limit.");
        var frame = new byte[bytes.Length + 1];
        bytes.CopyTo(frame, 0);
        frame[^1] = (byte)'\n';
        return frame;
    }

    public static JsonElement Decode(ReadOnlySpan<byte> bytes)
    {
        if (bytes.Length > 0 && bytes[^1] == (byte)'\n') bytes = bytes[..^1];
        if (bytes.Length > 0 && bytes[^1] == (byte)'\r') bytes = bytes[..^1];
        if (bytes.Length > MaxFrameBytes) throw Error("frame_too_large", "Message exceeds the frame limit.");
        if (bytes.Length == 0 || bytes.Contains((byte)'\n') || bytes.Contains((byte)'\r'))
            throw Error("invalid_json", "The frame is empty or contains an unescaped line break.");
        try
        {
            // JSON accepts UTF-8 only; decoding first also rejects invalid byte sequences in strings.
            var json = StrictUtf8.GetString(bytes);
            // Parse into a bounded 1 MiB document, then apply the shared depth rule with root=0.
            // Keeping parsing and contract depth separate avoids off-by-one container semantics.
            using var document = JsonDocument.Parse(json, new JsonDocumentOptions { MaxDepth = 1024 });
            var message = document.RootElement.Clone();
            Validate(message);
            return message;
        }
        catch (Exception ex) when (ex is JsonException or DecoderFallbackException)
        {
            if (ex is JsonException && Regex.IsMatch(StrictUtf8.GetString(bytes), "(?<![A-Za-z0-9_\"])(?:NaN|Infinity|-Infinity)(?=[,}\\]\\s])"))
                throw Error("invalid_message", "Communication numbers must be finite.");
            throw Error("invalid_json", "The frame is not valid UTF-8 JSON.");
        }
    }

    public static void Validate(JsonElement message)
    {
        try { ValidateCore(message); }
        catch (InvalidOperationException)
        {
            // System.Text.Json defers decoding escaped UTF-16 until GetString/Name is accessed.
            throw Error("json_limit", "The message contains invalid Unicode.");
        }
    }

    private static void ValidateCore(JsonElement message)
    {
        if (message.ValueKind != JsonValueKind.Object) throw Error("invalid_message", "Expected a JSON object.");
        CheckValue(message, 0);
        var type = RequiredString(message, "type", 32);
        if (type is not ("hello" or "request" or "response" or "event"))
            throw Error("invalid_message", "Unknown message type.");
        var allowed = new HashSet<string>(StringComparer.Ordinal)
        { "type", "protocol_major", "protocol_minor", "session_id", "payload" };
        if (type != "hello") allowed.UnionWith(new[] { "request_id", "operation_id", "task_id", "run_id", "document_id", "stream_id", "revision", "expected_revision", "sequence" });
        if (type == "request") allowed.Add("method");
        if (type == "response") allowed.UnionWith(new[] { "ok", "error" });
        if (type == "event") allowed.Add("event");
        if (message.EnumerateObject().Any(field => !allowed.Contains(field.Name)))
            throw Error("invalid_message", "Unknown envelope field.");
        var major = Integer(message, "protocol_major");
        var minor = Integer(message, "protocol_minor");
        if (major is < 1 or > 65535 || minor is < 0 or > 65535)
            throw Error("invalid_message", "Invalid protocol version.");
        if (!Identity.IsMatch(RequiredString(message, "session_id", 128))) throw Error("invalid_message", "Invalid session identity.");
        foreach (var name in new[] { "request_id", "operation_id", "task_id", "run_id", "document_id", "stream_id" })
            if (message.TryGetProperty(name, out _) && !Identity.IsMatch(RequiredString(message, name)))
                throw Error("invalid_message", "Invalid object identity.");
        foreach (var name in new[] { "revision", "expected_revision", "sequence" })
            if (message.TryGetProperty(name, out _) && Integer(message, name) < (name == "sequence" ? 1 : 0))
                throw Error("invalid_message", "Invalid revision or event sequence.");
        if (type is "request" or "response") RequiredString(message, "request_id", 128);
        if (type == "request" && !Method.IsMatch(RequiredString(message, "method", 128))) throw Error("invalid_message", "Invalid method name.");
        if (message.TryGetProperty("operation_id", out _)) RequiredString(message, "operation_id", 128);
        if (type == "event")
        {
            if (!Method.IsMatch(RequiredString(message, "event", 128))) throw Error("invalid_message", "Invalid event name.");
            RequiredString(message, "stream_id", 128);
            if (Integer(message, "sequence") < 1) throw Error("invalid_message", "Invalid event sequence.");
        }
        if (message.TryGetProperty("payload", out var payload) && payload.ValueKind != JsonValueKind.Object)
            throw Error("invalid_message", "Expected an object payload.");
        if (type is "hello" or "request" or "event" && !message.TryGetProperty("payload", out _))
            throw Error("invalid_message", "Missing payload.");
        if (type == "response")
        {
            if (!message.TryGetProperty("ok", out var ok) || ok.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                throw Error("invalid_message", "A response must carry an explicit outcome.");
            var hasPayload = message.TryGetProperty("payload", out _);
            var hasError = message.TryGetProperty("error", out var error);
            if (ok.GetBoolean() ? !hasPayload || hasError : hasPayload || !hasError)
                throw Error("invalid_message", "Response payload and error must match its outcome.");
            if (hasError)
            {
                if (error.ValueKind != JsonValueKind.Object || error.EnumerateObject().Count() != 3
                    || !error.TryGetProperty("actions", out var actions) || actions.ValueKind != JsonValueKind.Array
                    || actions.GetArrayLength() > 16 || actions.EnumerateArray().Any(action => action.ValueKind != JsonValueKind.String || CharacterCount(action.GetString()!) > 256)
                    || !Method.IsMatch(RequiredString(error, "code", 128))
                    || !error.TryGetProperty("message", out var explanation) || explanation.ValueKind != JsonValueKind.String
                    || CharacterCount(explanation.GetString()!) is < 1 or > 4096)
                    throw Error("invalid_message", "Invalid structured error.");
            }
        }
    }

    public static string RequiredString(JsonElement value, string name, int maximum = 128)
    {
        if (!value.TryGetProperty(name, out var item) || item.ValueKind != JsonValueKind.String)
            throw Error("invalid_message", $"Missing or invalid field: {name}.");
        var text = item.GetString()!;
        if (text.Length == 0 || CharacterCount(text) > maximum || text.Any(char.IsControl))
            throw Error("invalid_message", $"Missing or invalid field: {name}.");
        return text;
    }

    public static long Integer(JsonElement value, string name)
    {
        if (!value.TryGetProperty(name, out var item) || item.ValueKind != JsonValueKind.Number || !item.TryGetInt64(out var number))
            throw Error("invalid_message", $"Missing or invalid integer: {name}.");
        return number;
    }

    private static void CheckValue(JsonElement value, int depth)
    {
        if (depth > 32) throw Error("json_limit", "JSON nesting exceeds the limit.");
        if (value.ValueKind == JsonValueKind.Object)
        {
            var names = new HashSet<string>(StringComparer.Ordinal);
            foreach (var field in value.EnumerateObject())
            {
                if (CharacterCount(field.Name) > 128 || !names.Add(field.Name))
                    throw Error("invalid_message", "Duplicate or invalid object fields.");
                if (names.Count > 256) throw Error("json_limit", "Object field count exceeds the limit.");
                CheckValue(field.Value, depth + 1);
            }
        }
        else if (value.ValueKind == JsonValueKind.Array)
        {
            if (value.GetArrayLength() > 10000) throw Error("json_limit", "Array exceeds the limit.");
            foreach (var item in value.EnumerateArray()) CheckValue(item, depth + 1);
        }
        else if (value.ValueKind == JsonValueKind.String && CharacterCount(value.GetString()!) > 262144)
            throw Error("json_limit", "String exceeds the limit.");
        else if (value.ValueKind == JsonValueKind.Number && !value.TryGetInt64(out _))
        {
            var text = value.GetRawText();
            if (!text.Contains('.') && !text.Contains('e') && !text.Contains('E')
                || !value.TryGetDouble(out var number) || !double.IsFinite(number))
                throw Error("invalid_message", "Number exceeds the finite JSON range.");
        }
    }

    private static BridgeProtocolException Error(string code, string message) => new(code, message);
    public static bool IsMethodName(string text) => Method.IsMatch(text);

    private static JsonSerializerOptions CreateJsonOptions()
    {
        var options = new JsonSerializerOptions { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
        options.Converters.Add(new StrictStringConverter());
        return options;
    }

    private sealed class StrictStringConverter : JsonConverter<string>
    {
        public override string? Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options)
        {
            var text = reader.GetString();
            if (text is not null) CharacterCount(text);
            return text;
        }

        public override void Write(Utf8JsonWriter writer, string value, JsonSerializerOptions options)
        {
            CharacterCount(value);
            writer.WriteStringValue(value);
        }

        public override void WriteAsPropertyName(Utf8JsonWriter writer, string value, JsonSerializerOptions options)
        {
            CharacterCount(value);
            writer.WritePropertyName(value);
        }
    }

    private static int CharacterCount(string text)
    {
        var count = 0;
        for (var index = 0; index < text.Length; index++, count++)
        {
            if (!char.IsSurrogate(text[index])) continue;
            if (!char.IsHighSurrogate(text[index]) || index + 1 >= text.Length || !char.IsLowSurrogate(text[index + 1]))
                throw Error("json_limit", "Invalid Unicode surrogate.");
            index++;
        }
        return count;
    }
}

public sealed class JsonlFrameDecoder
{
    private readonly MemoryStream _partial = new();
    private bool _finished;

    public IReadOnlyList<JsonElement> Feed(ReadOnlySpan<byte> bytes)
    {
        var messages = new List<JsonElement>();
        if (_finished) throw new BridgeProtocolException("stream_closed", "The stream has already finished.");
        try
        {
            foreach (var item in bytes)
            {
                if (item == (byte)'\n')
                {
                    var frame = _partial.ToArray();
                    _partial.SetLength(0);
                    var length = frame.Length;
                    if (length > 0 && frame[length - 1] == (byte)'\r') length--;
                    messages.Add(BridgeProtocol.Decode(frame.AsSpan(0, length)));
                }
                else
                {
                    if (_partial.Length >= BridgeProtocol.MaxFrameBytes
                        && !(_partial.Length == BridgeProtocol.MaxFrameBytes && item == (byte)'\r'))
                        throw new BridgeProtocolException("frame_too_large", "Message exceeds the frame limit.");
                    _partial.WriteByte(item);
                }
            }
        }
        catch (BridgeProtocolException)
        {
            _partial.SetLength(0);
            _finished = true;
            throw;
        }
        return messages;
    }

    public void Finish()
    {
        _finished = true;
        if (_partial.Length != 0)
        {
            _partial.SetLength(0);
            throw new BridgeProtocolException("incomplete_frame", "The host disconnected inside a message.");
        }
    }
}
