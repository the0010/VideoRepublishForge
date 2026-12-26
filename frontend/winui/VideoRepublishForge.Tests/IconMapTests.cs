using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class IconMapTests
{
    [Fact]
    public void EveryCodePointIsInTheSegoeIconRange()
    {
        Assert.NotEmpty(IconMap.All);
        foreach (var (name, codePoint) in IconMap.All)
            Assert.True(codePoint is >= IconMap.FirstCodePoint and <= IconMap.LastCodePoint, $"{name} = U+{codePoint:X4} is outside E700-F8FF");
    }

    [Fact]
    public void EveryGlyphIsOneCharacterFromTheMap()
    {
        foreach (var name in IconMap.Names)
        {
            var glyph = IconMap.Glyph(name);
            Assert.Single(glyph);
            Assert.Equal(IconMap.CodePoint(name), glyph[0]);
        }
    }

    [Fact]
    public void AnUnknownNameIsAProgrammingError() => Assert.Throws<ArgumentException>(() => IconMap.Glyph("NoSuchIcon"));

    [Fact]
    public void CommandIconsAreNotSharedBetweenDifferentMeanings()
    {
        // One icon, one meaning (appendix A 6.6). The status glyphs deliberately reuse the command glyph of the same idea
        // (Running = Sync, Paused = Pause, Completed = CheckMark); every other code point may appear under one name only.
        var statusAliases = new HashSet<string> { "StatusRunning", "StatusPaused", "StatusCompleted" };
        var owners = new Dictionary<int, string>();
        foreach (var (name, codePoint) in IconMap.All.Where(entry => !statusAliases.Contains(entry.Key)))
            Assert.True(owners.TryAdd(codePoint, name), $"{name} and {owners.GetValueOrDefault(codePoint)} share U+{codePoint:X4}");
    }

    [Theory]
    [InlineData("translation", LineIconKind.Edit)]
    [InlineData("speech", LineIconKind.Microphone)]
    [InlineData("online", LineIconKind.Film)]            // not Download: "download" is an action inside the page
    [InlineData("submission", LineIconKind.Send)]        // not Upload
    [InlineData("terms", LineIconKind.Book)]
    [InlineData("components", LineIconKind.Package)]
    [InlineData("settings", LineIconKind.Settings)]
    public void EveryNavigationEntryHasItsProductLineIcon(string tag, LineIconKind expected)
    {
        Assert.True(IconMap.TryGetNavIcon(tag, out var kind));
        Assert.Equal(expected, kind);
        Assert.Equal(expected, IconMap.NavIcon(tag));
    }

    [Fact]
    public void TheNavigationTagsAreExactlyTheSevenEntries() =>
        Assert.Equal(new[] { "components", "online", "settings", "speech", "submission", "terms", "translation" }, IconMap.NavTags.OrderBy(tag => tag).ToArray());

    [Fact]
    public void ANavigationTagWithoutAnIconIsReported()
    {
        Assert.False(IconMap.TryGetNavIcon("nothing", out _));
        Assert.False(IconMap.TryGetNavIcon(null, out _));
        Assert.Throws<ArgumentException>(() => IconMap.NavIcon("nothing"));
    }

    [Fact]
    public void TheLineIconKindsAreTheSixteenQtOutlines() => Assert.Equal(16, Enum.GetValues<LineIconKind>().Length);

    [Fact]
    public void TheThemeSwitchIconsAreThreeDifferentGlyphs() =>
        Assert.Equal(3, new[] { "Brightness", "QuietHours", "Monitor" }.Select(IconMap.Glyph).Distinct().Count());
}
