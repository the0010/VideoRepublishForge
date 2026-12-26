using System.Text;
using System.Text.Json;
using VideoRepublishForge.Contracts;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class BridgeProtocolTests
{
    private static string Fixture(string name) => Path.Combine(AppContext.BaseDirectory, "Fixtures", name);

    [Fact]
    public void SharedPythonAndCSharpValidMessagesRoundTrip()
    {
        var count = 0;
        foreach (var line in File.ReadLines(Fixture("valid-messages.jsonl")))
        {
            var decoded = BridgeProtocol.Decode(Encoding.UTF8.GetBytes(line));
            var roundTrip = BridgeProtocol.Decode(BridgeProtocol.Encode(decoded));
            Assert.Equal(JsonSerializer.Serialize(decoded), JsonSerializer.Serialize(roundTrip));
            count++;
        }
        Assert.Equal(37, count);
    }

    [Fact]
    public void SharedInvalidMessagesAreRejectedWithMatchingErrorCodes()
    {
        using var fixtures = JsonDocument.Parse(File.ReadAllText(Fixture("invalid-messages.json")));
        foreach (var item in fixtures.RootElement.EnumerateArray())
        {
            var exception = Assert.Throws<BridgeProtocolException>(() => BridgeProtocol.Decode(Encoding.UTF8.GetBytes(item.GetProperty("frame").GetString()!)));
            Assert.Equal(item.GetProperty("expected_code").GetString(), exception.Code);
        }
    }

    [Fact]
    public void DecoderAcceptsChineseAcrossByteBoundariesAndContinuousFrames()
    {
        var message = BridgeProtocol.Message("request", "test-session", new { text = "中文\n多行" }, "request-1", "documents.rows");
        var frame = BridgeProtocol.Encode(message);
        var decoder = new JsonlFrameDecoder();
        var decoded = new List<JsonElement>();
        foreach (var value in frame.Concat(frame)) decoded.AddRange(decoder.Feed(new[] { value }));
        decoder.Finish();
        Assert.Equal(2, decoded.Count);
        Assert.Equal("中文\n多行", decoded[0].GetProperty("payload").GetProperty("text").GetString());
    }

    [Fact]
    public void DecoderRejectsTruncatedFrameAndFurtherInputAfterEof()
    {
        var decoder = new JsonlFrameDecoder();
        decoder.Feed(Encoding.UTF8.GetBytes("{\"type\":"));
        Assert.Equal("incomplete_frame", Assert.Throws<BridgeProtocolException>(decoder.Finish).Code);
        Assert.Equal("stream_closed", Assert.Throws<BridgeProtocolException>(() => decoder.Feed(new byte[] { 10 })).Code);
    }

    [Fact]
    public void DecoderRejectsInvalidUtf8()
    {
        Assert.Equal("invalid_json", Assert.Throws<BridgeProtocolException>(() => BridgeProtocol.Decode(new byte[] { 0xff })).Code);
    }

    [Fact]
    public void DecoderEnforcesByteLimitBeforeUnboundedBufferGrowth()
    {
        var decoder = new JsonlFrameDecoder();
        decoder.Feed(new byte[BridgeProtocol.MaxFrameBytes]);
        Assert.Equal("frame_too_large", Assert.Throws<BridgeProtocolException>(() => decoder.Feed(new byte[] { 32 })).Code);
    }

    [Fact]
    public void FrameLimitCountsUtf8BytesRatherThanCharacters()
    {
        var text = new string('中', 200000);
        var message = BridgeProtocol.Message("hello", "test-session", new { a = text, b = text });
        Assert.Equal("frame_too_large", Assert.Throws<BridgeProtocolException>(() => BridgeProtocol.Encode(message)).Code);
    }

    [Fact]
    public void TransportAllowsFiniteSettingsNumbers()
    {
        var message = BridgeProtocol.Message("request", "session-1", new { opacity = 0.75 }, "req-1", "settings.update");
        Assert.Equal(0.75, BridgeProtocol.Decode(BridgeProtocol.Encode(message)).GetProperty("payload").GetProperty("opacity").GetDouble());
    }

    [Fact]
    public void BadFramePermanentlyClosesDecoderInsteadOfResumingAtNextLine()
    {
        var decoder = new JsonlFrameDecoder();
        Assert.Equal("invalid_json", Assert.Throws<BridgeProtocolException>(() => decoder.Feed(Encoding.UTF8.GetBytes("not-json\n"))).Code);
        var valid = BridgeProtocol.Encode(BridgeProtocol.Message("hello", "session", new { }));
        Assert.Equal("stream_closed", Assert.Throws<BridgeProtocolException>(() => decoder.Feed(valid)).Code);
    }

    [Fact]
    public void CrLfDoesNotConsumeThePayloadByteBudget()
    {
        var encoded = BridgeProtocol.Encode(BridgeProtocol.Message("hello", "session", new { }));
        var maximum = new byte[BridgeProtocol.MaxFrameBytes + 2];
        Array.Fill(maximum, (byte)' ');
        encoded.AsSpan(0, encoded.Length - 1).CopyTo(maximum);
        maximum[^2] = (byte)'\r';
        maximum[^1] = (byte)'\n';
        Assert.Single(new JsonlFrameDecoder().Feed(maximum));
    }

    [Theory]
    [InlineData("\\ud800")]
    [InlineData("\\udfff")]
    public void EscapedUnpairedSurrogateHasTheSharedLimitError(string escaped)
    {
        var json = "{\"type\":\"hello\",\"protocol_major\":1,\"protocol_minor\":0,\"session_id\":\"session\",\"payload\":{\"text\":\"" + escaped + "\"}}";
        Assert.Equal("json_limit", Assert.Throws<BridgeProtocolException>(() => BridgeProtocol.Decode(Encoding.UTF8.GetBytes(json))).Code);
    }

    [Fact]
    public void OutgoingUnpairedSurrogateIsRejectedBeforeSerializerReplacesIt()
    {
        Assert.Equal("json_limit", Assert.Throws<BridgeProtocolException>(() => BridgeProtocol.Message("hello", "session", new { text = "\ud800" })).Code);
    }

    [Fact]
    public void SupplementaryCharactersCountAsSingleUnicodeScalars()
    {
        var value = string.Concat(Enumerable.Repeat("😀", 140000));
        var json = "{\"type\":\"hello\",\"protocol_major\":1,\"protocol_minor\":0,\"session_id\":\"session\",\"payload\":{\"text\":\"" + value + "\"}}";
        Assert.Equal(value, BridgeProtocol.Decode(Encoding.UTF8.GetBytes(json)).GetProperty("payload").GetProperty("text").GetString());
    }

    [Fact]
    public void ObjectAndArrayLimitsUseTheSharedErrorCategory()
    {
        var fields = Enumerable.Range(0, 257).ToDictionary(index => $"item{index}", _ => 1);
        var objectMessage = BridgeProtocol.Message("hello", "session", fields);
        Assert.Equal("json_limit", Assert.Throws<BridgeProtocolException>(() => BridgeProtocol.Encode(objectMessage)).Code);
        var arrayMessage = BridgeProtocol.Message("hello", "session", new { items = new int[10001] });
        Assert.Equal("json_limit", Assert.Throws<BridgeProtocolException>(() => BridgeProtocol.Encode(arrayMessage)).Code);
    }

    [Fact]
    public void DepthLimitUsesRootZeroAndRejectsBeforeApplicationDispatch()
    {
        var prefix = "{\"type\":\"hello\",\"protocol_major\":1,\"protocol_minor\":0,\"session_id\":\"session\",\"payload\":{\"nested\":";
        var json = prefix + new string('[', 31) + "0" + new string(']', 31) + "}}";
        Assert.Equal("json_limit", Assert.Throws<BridgeProtocolException>(() => BridgeProtocol.Decode(Encoding.UTF8.GetBytes(json))).Code);
    }
}
