using System.Text.Json;
using VideoRepublishForge.Contracts;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class HostJsonTests
{
    private static JsonElement Parse(string json) => JsonDocument.Parse(json).RootElement.Clone();

    [Fact]
    public void ReadersReturnFallbacksForMissingOrWrongTypedFields()
    {
        var value = Parse("""{"a":"text","n":7,"d":0.5,"b":false,"nested":{"x":1},"list":["p",2,"q"],"nothing":null}""");
        Assert.Equal("text", value.Str("a"));
        Assert.Equal("fallback", value.Str("n", "fallback"));
        Assert.Equal("", value.Str("missing"));
        Assert.Equal(7, value.Int("n"));
        Assert.Equal(-1, value.Int("a", -1));
        Assert.Equal(0.5, value.Num("d"));
        Assert.False(value.Bool("b", true));
        Assert.True(value.Bool("missing", true));
        Assert.True(value.Bool("a", true));
        Assert.Equal(1, value.Obj("nested").Int("x"));
        Assert.Equal(JsonValueKind.Undefined, value.Obj("a").ValueKind);
        Assert.Equal(new[] { "p", "q" }, value.Strings("list"));
        Assert.Equal(3, value.Items("list").Count);
        Assert.Equal("", value.Str("nothing"));
        Assert.Empty(value.Items("missing"));
    }

    [Fact]
    public void NeedsDecisionOnlyForTheHostsDecisionStatus()
    {
        Assert.True(Parse("""{"status":"needs_decision"}""").NeedsDecision());
        Assert.False(Parse("""{"status":"started"}""").NeedsDecision());
        Assert.False(Parse("[]").NeedsDecision());
    }

    [Fact]
    public void ReadersAreSafeOnNonObjectPayloads()
    {
        var array = Parse("[1,2]");
        Assert.Equal("", array.Str("x"));
        Assert.Equal(0, array.Int("x"));
        Assert.Empty(array.Items("x"));
    }

    [Fact]
    public void HostErrorsKeepTheirOwnExplanation()
    {
        Assert.Equal("宿主说明", HostJson.Describe(new BridgeProtocolException("revision_conflict", "宿主说明")));
        Assert.Contains("后台服务没有及时响应", HostJson.Describe(new TimeoutException()));
    }
}
