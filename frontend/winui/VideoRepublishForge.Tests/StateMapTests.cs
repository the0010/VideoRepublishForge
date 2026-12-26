using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class StateMapTests
{
    [Theory]
    [InlineData("waiting", BadgeKind.Neutral)]
    [InlineData("preflight", BadgeKind.Running)]
    [InlineData("running", BadgeKind.Running)]
    [InlineData("done", BadgeKind.Completed)]
    [InlineData("failed", BadgeKind.Failed)]
    [InlineData("stopped", BadgeKind.Paused)]
    [InlineData("something-new", BadgeKind.Neutral)]
    [InlineData("", BadgeKind.Neutral)]
    [InlineData(null, BadgeKind.Neutral)]
    public void SpeechStates(string? state, BadgeKind expected) => Assert.Equal(expected, StateMap.ForSpeech(state));

    [Theory]
    [InlineData("queued", BadgeKind.Neutral)]
    [InlineData("running", BadgeKind.Running)]
    [InlineData("paused", BadgeKind.Paused)]
    [InlineData("suspended", BadgeKind.Paused)]
    [InlineData("completed", BadgeKind.Completed)]
    [InlineData("failed", BadgeKind.Failed)]
    [InlineData("cancelled", BadgeKind.Neutral)]
    [InlineData("RUNNING", BadgeKind.Running)]
    public void OnlineStates(string state, BadgeKind expected) => Assert.Equal(expected, StateMap.ForOnline(state));

    [Theory]
    [InlineData("queued", false, BadgeKind.Neutral)]
    [InlineData("running", false, BadgeKind.Running)]
    [InlineData("completed", false, BadgeKind.Completed)]
    [InlineData("failed", false, BadgeKind.Failed)]
    [InlineData("failed", true, BadgeKind.NeedsCheck)]       // outcome unknown: not a plain failure
    [InlineData("completed", true, BadgeKind.Completed)]     // the flag only matters for a failure
    [InlineData("cancelled", false, BadgeKind.Neutral)]
    public void SubmissionStates(string state, bool needsCheck, BadgeKind expected) =>
        Assert.Equal(expected, StateMap.ForSubmission(state, needsCheck));

    [Theory]
    [InlineData("running", BadgeKind.Running)]
    [InlineData("cancelling", BadgeKind.Neutral)]
    [InlineData("paused", BadgeKind.Paused)]
    [InlineData("completed", BadgeKind.Completed)]
    [InlineData("failed", BadgeKind.Failed)]
    [InlineData("pending", BadgeKind.Neutral)]
    public void TranslationStates(string state, BadgeKind expected) => Assert.Equal(expected, StateMap.ForTranslation(state));

    [Fact]
    public void EveryKindHasAGlyphAndAWordSoColourIsNeverTheOnlySignal()
    {
        var glyphs = new HashSet<string>();
        foreach (var kind in Enum.GetValues<BadgeKind>())
        {
            var glyph = StateMap.Glyph(kind);
            Assert.Single(glyph);
            Assert.InRange(glyph[0], '', '');                 // Segoe icon private-use range
            Assert.True(glyphs.Add(glyph), $"{kind} shares its glyph");
            Assert.False(string.IsNullOrWhiteSpace(StateMap.DefaultText(kind)));
        }
    }

    [Fact]
    public void AutomationNameUsesTheQtWording() => Assert.Equal("状态：失败", StateMap.AutomationName("失败"));
}
