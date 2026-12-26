using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>S1-S3 of the submission page: react to the CHANGE of a snapshot field, not to its level.</summary>
public sealed class SubmissionReloadEdgeTests
{
    [Fact]
    public void CategoryListIsReloadedOnceWhenARefreshFinishes()
    {
        var edge = new SubmissionReloadEdge();
        // A page that starts while nothing is refreshing, then a long upload: a stream of identical snapshots.
        for (var i = 0; i < 5; i++) Assert.False(edge.CategoriesRefreshFinished(false));
        Assert.False(edge.CategoriesRefreshFinished(true));    // refresh starts
        Assert.False(edge.CategoriesRefreshFinished(true));    // still running
        Assert.True(edge.CategoriesRefreshFinished(false));    // finished: reload exactly here
        for (var i = 0; i < 5; i++) Assert.False(edge.CategoriesRefreshFinished(false));
        Assert.False(edge.CategoriesRefreshFinished(true));
        Assert.True(edge.CategoriesRefreshFinished(false));    // a second refresh is a second edge
    }

    [Fact]
    public void DraftsNoticeIsShownWhenItChangesAndNotAgainAfterTheUserClosedIt()
    {
        var edge = new SubmissionReloadEdge();
        Assert.False(edge.DraftsNoticeChanged(""));
        Assert.True(edge.DraftsNoticeChanged("草稿文件损坏，已回退"));
        Assert.False(edge.DraftsNoticeChanged("草稿文件损坏，已回退"));   // the same snapshot field repeated 0.4 s later
        Assert.False(edge.DraftsNoticeChanged("草稿文件损坏，已回退"));
        Assert.True(edge.DraftsNoticeChanged("另一条草稿提示"));
        Assert.False(edge.DraftsNoticeChanged(""));                       // cleared by the host
        Assert.True(edge.DraftsNoticeChanged("另一条草稿提示"));          // a new occurrence is shown again
    }

    [Fact]
    public void AddedSubtitleTakesTheFirstUnusedLanguage()
    {
        var available = new[] { "zh-CN", "en", "ja" };
        Assert.Equal("zh-CN", SubmissionReloadEdge.FirstUnusedLanguage(available, Array.Empty<string?>()));
        Assert.Equal("en", SubmissionReloadEdge.FirstUnusedLanguage(available, new string?[] { "zh-CN" }));
        Assert.Equal("ja", SubmissionReloadEdge.FirstUnusedLanguage(available, new string?[] { "en", "zh-CN" }));
        Assert.Equal("zh-CN", SubmissionReloadEdge.FirstUnusedLanguage(available, new string?[] { "en", "zh-CN", "ja" }));   // all used
        Assert.Equal("en", SubmissionReloadEdge.FirstUnusedLanguage(available, new string?[] { null, "", "zh-CN" }));        // empty rows do not count
        Assert.Equal("zh", SubmissionReloadEdge.FirstUnusedLanguage(Array.Empty<string>(), Array.Empty<string?>()));
    }
}
