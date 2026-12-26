using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>The words of the page's primary action: the scope is always in the name.</summary>
public sealed class PrimaryActionTests
{
    private static readonly ScopeFacts None = new(0, 0, 0);

    [Fact]
    public void AutoUsesTheTickedFilesWhenThereAreAnyElseTheOpenFile()
    {
        var current = new ScopeFacts(1, 0, 10);
        var ticked = new ScopeFacts(3, 0, 30);
        var selected = PrimaryActions.For(current, ticked);
        Assert.Equal("开始翻译（所选 3 个）", selected.Text);
        Assert.Equal(TranslateScope.Checked, selected.Scope);
        var opened = PrimaryActions.For(current, None);
        Assert.Equal("开始翻译（当前文件）", opened.Text);
        Assert.Equal(TranslateScope.Current, opened.Scope);
    }

    [Fact]
    public void CheckedFilesTakePriorityEvenWhenTheOpenFileHasUntranslatedRows()
    {
        var current = new ScopeFacts(1, 2, 8);
        var ticked = new ScopeFacts(3, 30, 0);
        var action = PrimaryActions.For(current, ticked);
        Assert.Equal(("导出译文（所选 3 个）", true, "export", TranslateScope.Checked),
            (action.Text, action.Enabled, action.Kind, action.Scope));
    }

    [Fact]
    public void CheckedFilesWorkWithoutAnOpenFile()
    {
        var action = PrimaryActions.For(None, new ScopeFacts(2, 3, 7));
        Assert.Equal(("继续翻译（所选 2 个）", true, TranslateScope.Checked), (action.Text, action.Enabled, action.Scope));
    }

    [Fact]
    public void PartlyTranslatedMeansContinueAndNothingTranslatedMeansStart()
    {
        Assert.StartsWith("继续翻译", PrimaryActions.For(new ScopeFacts(1, 5, 5), None).Text);
        Assert.StartsWith("开始翻译", PrimaryActions.For(new ScopeFacts(1, 0, 5), None).Text);
    }

    [Fact]
    public void WhenEverythingInTheScopeIsTranslatedTheActionIsToExport()
    {
        var action = PrimaryActions.For(new ScopeFacts(1, 10, 0), None);
        Assert.Equal(("导出译文（当前文件）", true, "export"), (action.Text, action.Enabled, action.Kind));
    }

    [Fact]
    public void AnEmptyWorkspaceDisablesTheActionAndSaysWhy()
    {
        var action = PrimaryActions.For(None, None);
        Assert.False(action.Enabled);
        Assert.Contains("当前文件", action.Text);
        Assert.NotEqual(string.Empty, action.Tip);
    }
}

/// <summary>A task re-sends the tail of its log with every update; only the lines that are new may be appended.</summary>
public sealed class LogTailTests
{
    [Fact]
    public void TheFirstTailIsAllNew() =>
        Assert.Equal(new[] { "a", "b" }, LogBuffer.NewLines(Array.Empty<string>(), new[] { "a", "b" }));

    [Fact]
    public void OverlappingLinesAreNotRepeated() =>
        Assert.Equal(new[] { "d" }, LogBuffer.NewLines(new[] { "a", "b", "c" }, new[] { "b", "c", "d" }));

    [Fact]
    public void AnUnchangedTailAddsNothing() =>
        Assert.Empty(LogBuffer.NewLines(new[] { "a", "b" }, new[] { "a", "b" }));

    [Fact]
    public void NoOverlapMeansEveryLineIsNew() =>
        Assert.Equal(new[] { "x", "y" }, LogBuffer.NewLines(new[] { "a", "b" }, new[] { "x", "y" }));

    [Fact]
    public void AnEmptyTailAddsNothing() =>
        Assert.Empty(LogBuffer.NewLines(new[] { "a" }, Array.Empty<string>()));

    [Fact]
    public void TheLongestOverlapWins() =>
        Assert.Equal(new[] { "b" }, LogBuffer.NewLines(new[] { "x", "a", "a" }, new[] { "a", "a", "b" }));
}
