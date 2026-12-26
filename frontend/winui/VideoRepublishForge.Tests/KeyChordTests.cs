using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class KeyChordTests
{
    [Theory]
    [InlineData("O", true, false, false, "Ctrl+O")]
    [InlineData("Enter", true, false, false, "Ctrl+Enter")]
    [InlineData("F6", false, false, false, "F6")]
    [InlineData("N", true, true, false, "Ctrl+Shift+N")]
    [InlineData("Number3", true, false, false, "Ctrl+3")]
    [InlineData("X", true, true, true, "Ctrl+Alt+Shift+X")]
    public void DisplayText(string key, bool ctrl, bool shift, bool alt, string expected) =>
        Assert.Equal(expected, new KeyChord(key, ctrl, shift, alt).Display);

    [Fact]
    public void ProductChordsAreDistinct()
    {
        var chords = new[] { KeyChords.Open, KeyChords.Find, KeyChords.Log, KeyChords.Save, KeyChords.Submit, KeyChords.NextRegion, KeyChords.Delete, KeyChords.NextRoute, KeyChords.PreviousRoute }
            .Concat(Enumerable.Range(1, 6).Select(KeyChords.Page)).ToList();
        Assert.Equal(chords.Count, chords.Distinct().Count());
        Assert.Equal("Ctrl+1", KeyChords.Page(1).Display);
        Assert.Throws<ArgumentOutOfRangeException>(() => KeyChords.Page(0));
    }

    [Fact]
    public void RegistryRefusesASecondCommandOnTheSameChordInOneScope()
    {
        var registry = new KeyBindingRegistry();
        Assert.True(registry.TryRegister("speech", KeyChords.Open, "add-media"));
        Assert.True(registry.TryRegister("speech", KeyChords.Open, "add-media"));          // the same command again is fine
        Assert.False(registry.TryRegister("speech", KeyChords.Open, "something-else"));
        Assert.True(registry.TryRegister("online", KeyChords.Open, "something-else"));      // another scope is independent
        Assert.Equal("add-media", registry.CommandFor("speech", KeyChords.Open));
    }

    [Fact]
    public void UnregisterFreesTheChord()
    {
        var registry = new KeyBindingRegistry();
        registry.TryRegister("page", KeyChords.Save, "save");
        Assert.True(registry.Unregister("page", KeyChords.Save));
        Assert.False(registry.Unregister("page", KeyChords.Save));
        Assert.True(registry.TryRegister("page", KeyChords.Save, "other"));
        Assert.Single(registry.Bindings("page"));
    }
}
