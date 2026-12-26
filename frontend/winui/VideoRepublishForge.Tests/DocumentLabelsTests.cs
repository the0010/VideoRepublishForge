using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>Names and states of the translation page's file list (the Qt <c>_shortest_distinguishing_parent</c> cases, and the row state table).</summary>
public sealed class DocumentLabelsTests
{
    [Theory]
    [InlineData(@"D:\subs\ep01.srt", "ep01.srt")]
    [InlineData("/home/me/subs/ep01.srt", "ep01.srt")]
    [InlineData("ep01.srt", "ep01.srt")]
    [InlineData(@"D:\subs\", "subs")]
    public void FileNameIsTheLastSegmentForBothSeparators(string path, string expected) =>
        Assert.Equal(expected, DocumentLabels.FileName(path));

    [Fact]
    public void AUniqueNameNeedsNoSuffix() =>
        Assert.Equal(string.Empty, DocumentLabels.DistinguishingParent(@"D:\a\x.srt", new[] { @"D:\a\x.srt" }));

    [Fact]
    public void TheLastFolderIsEnoughWhenItDiffers()
    {
        var paths = new[] { @"D:\season1\x.srt", @"D:\season2\x.srt" };
        Assert.Equal("season1", DocumentLabels.DistinguishingParent(paths[0], paths));
        Assert.Equal("season2", DocumentLabels.DistinguishingParent(paths[1], paths));
    }

    [Fact]
    public void MoreFoldersAreAddedUntilTheyDiffer()
    {
        // The last folder is "en" for both, so the second-to-last decides.
        var paths = new[] { @"D:\show\a\en\x.srt", @"D:\show\b\en\x.srt", @"D:\show\b\fr\x.srt" };
        Assert.Equal("a/en", DocumentLabels.DistinguishingParent(paths[0], paths));
        Assert.Equal("b/en", DocumentLabels.DistinguishingParent(paths[1], paths));
        Assert.Equal("fr", DocumentLabels.DistinguishingParent(paths[2], paths));
    }

    [Fact]
    public void TheComparisonIgnoresCase()
    {
        var paths = new[] { @"D:\Show\x.srt", @"d:\show\x.srt" };
        // Same folders apart from case: no suffix can tell them apart, so the whole path is the label.
        Assert.Equal(paths[0], DocumentLabels.DistinguishingParent(paths[0], paths));
    }

    [Fact]
    public void TitlesAddTheFolderOnlyToSharedNames()
    {
        var titles = DocumentLabels.Titles(new[]
        {
            ("1", @"D:\one\x.srt", "x.srt"), ("2", @"D:\two\x.srt", "x.srt"), ("3", @"D:\one\y.srt", "y.srt"),
        });
        Assert.Equal("x.srt · one", titles["1"]);
        Assert.Equal("x.srt · two", titles["2"]);
        Assert.Equal("y.srt", titles["3"]);
    }

    [Fact]
    public void SharedNamesAreFoundWithoutRegardToCase()
    {
        var titles = DocumentLabels.Titles(new[] { ("1", @"D:\one\X.srt", "X.srt"), ("2", @"D:\two\x.SRT", "x.SRT") });
        Assert.EndsWith("· one", titles["1"]);
        Assert.EndsWith("· two", titles["2"]);
    }

    // ---- the state of a row -------------------------------------------------------------------------------------

    [Theory]
    [InlineData("running", 0, 5, "running", "翻译中", BadgeKind.Running)]
    [InlineData("waiting", 0, 5, "waiting", "等待", BadgeKind.Neutral)]
    [InlineData("paused", 2, 3, "paused", "已暂停", BadgeKind.Paused)]
    [InlineData("error", 0, 5, "attention", "失败", BadgeKind.Failed)]
    [InlineData("success", 5, 0, "done", "已完成", BadgeKind.Completed)]
    [InlineData("incomplete", 3, 2, "partial", "可继续", BadgeKind.Paused)]
    [InlineData("stopped", 3, 2, "partial", "可继续", BadgeKind.Paused)]
    [InlineData(null, 0, 5, "new", "未开始", BadgeKind.Neutral)]
    [InlineData(null, 5, 0, "done", "已完成", BadgeKind.Completed)]
    [InlineData(null, 1, 4, "partial", "可继续", BadgeKind.Paused)]
    public void TheStateComesFromTheTaskStatusThenTheCounts(string? task, int translated, int untranslated, string key, string label, BadgeKind kind)
    {
        var state = DocumentLabels.State(new DocumentFacts(false, "ok", false, translated, untranslated, task));
        Assert.Equal((key, label, kind), (state.Key, state.Label, state.Kind));
    }

    [Fact]
    public void AChangedOrMissingSourceOrALastErrorNeedsAttention()
    {
        Assert.Equal("attention", DocumentLabels.State(new DocumentFacts(false, "changed", false, 5, 0, null)).Key);
        Assert.Equal("attention", DocumentLabels.State(new DocumentFacts(false, "missing", false, 0, 5, null)).Key);
        Assert.Equal("attention", DocumentLabels.State(new DocumentFacts(false, "ok", true, 5, 0, null)).Key);
    }

    [Fact]
    public void TheHostRunningFlagMeansRunningEvenWithoutATaskStatus() =>
        Assert.Equal("running", DocumentLabels.State(new DocumentFacts(true, "ok", false, 1, 4, null)).Key);

    [Fact]
    public void AFinishedTaskDoesNotHideAChangedSource()
    {
        // "success" is not one of the statuses that win: the source problem is still what the user has to deal with.
        Assert.Equal("attention", DocumentLabels.State(new DocumentFacts(false, "changed", false, 5, 0, "success")).Key);
    }

    [Fact]
    public void EveryFilterKeyIsReachableFromAState()
    {
        var reachable = new[]
        {
            DocumentLabels.State(new DocumentFacts(true, "ok", false, 0, 1, null)), DocumentLabels.State(new DocumentFacts(false, "ok", false, 0, 1, "waiting")),
            DocumentLabels.State(new DocumentFacts(false, "ok", false, 0, 1, "paused")), DocumentLabels.State(new DocumentFacts(false, "ok", false, 0, 1, null)),
            DocumentLabels.State(new DocumentFacts(false, "ok", false, 1, 1, null)), DocumentLabels.State(new DocumentFacts(false, "ok", false, 1, 0, null)),
            DocumentLabels.State(new DocumentFacts(false, "missing", false, 1, 0, null)),
        }.Select(state => state.Key).ToHashSet();
        foreach (var (key, _) in DocumentLabels.Filters.Where(item => item.Key != "all")) Assert.Contains(key, reachable);
    }

    [Fact]
    public void AllMatchesEverythingAndAKeyMatchesItself()
    {
        var done = DocumentLabels.State(new DocumentFacts(false, "ok", false, 5, 0, null));
        Assert.True(DocumentLabels.Matches("all", done));
        Assert.True(DocumentLabels.Matches("done", done));
        Assert.False(DocumentLabels.Matches("running", done));
        Assert.Equal("全部", DocumentLabels.FilterLabel("nonsense"));
        Assert.Equal("已完成", DocumentLabels.FilterLabel("done"));
    }

    [Fact]
    public void TheProgressTextGroupsThousands() =>
        Assert.Equal("已译 1,200 / 3,000", DocumentLabels.Progress(1200, 3000));
}
