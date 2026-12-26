using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class NoticeCenterTests
{
    private static NoticeItem Item(string id, NoticeSeverity severity = NoticeSeverity.Info, string message = "text") => new(id, severity, message);

    [Theory]
    [InlineData(NoticeSeverity.Info, 4000)]
    [InlineData(NoticeSeverity.Success, 4000)]
    [InlineData(NoticeSeverity.Warning, 8000)]
    public void AutoDismissDurationDependsOnSeverity(NoticeSeverity severity, int milliseconds)
    {
        Assert.Equal(TimeSpan.FromMilliseconds(milliseconds), NoticeCenter.AutoDismissAfter(severity));
    }

    [Fact]
    public void ErrorsNeverDisappearByThemselves()
    {
        var center = new NoticeCenter();
        center.Post(Item("e", NoticeSeverity.Error), 0);
        Assert.Null(NoticeCenter.AutoDismissAfter(NoticeSeverity.Error));
        Assert.Null(center.NextDueMs);
        Assert.Empty(center.Tick(long.MaxValue / 2));
        Assert.Single(center.Active);
    }

    [Fact]
    public void TickRemovesOnlyWhatIsDue()
    {
        var center = new NoticeCenter();
        center.Post(Item("info"), 1000);                              // due 5000
        center.Post(Item("warn", NoticeSeverity.Warning), 1000);      // due 9000
        center.Post(Item("err", NoticeSeverity.Error), 1000);
        Assert.Equal(5000, center.NextDueMs);
        Assert.Empty(center.Tick(4999));
        Assert.Equal(new[] { "info" }, center.Tick(5000));
        Assert.Equal(9000, center.NextDueMs);
        Assert.Equal(new[] { "warn" }, center.Tick(9000));
        Assert.Equal(new[] { "err" }, center.Active.Select(item => item.Id));
        Assert.Null(center.NextDueMs);
    }

    [Fact]
    public void SameIdReplacesTheVisibleNoticeAndRestartsItsTimer()
    {
        var center = new NoticeCenter();
        Assert.True(center.Post(Item("a", message: "first"), 0));
        center.Post(Item("b"), 0);
        Assert.False(center.Post(Item("a", NoticeSeverity.Warning, "second"), 3000));
        Assert.Equal(new[] { "a", "b" }, center.Active.Select(item => item.Id));      // keeps its place
        Assert.Equal("second", center.Active[0].Message);
        Assert.Equal(NoticeSeverity.Warning, center.Active[0].Severity);
        Assert.Equal(new[] { "b" }, center.Tick(4000));                                // b (due 4000) goes, a (due 11000) stays
        Assert.Single(center.Active);
    }

    [Fact]
    public void RecentListKeepsTheLastTwentyNewestFirstWithoutDuplicates()
    {
        var center = new NoticeCenter();
        for (var i = 0; i < 25; i++) center.Post(Item("n" + i, NoticeSeverity.Error), i);
        Assert.Equal(NoticeCenter.RecentLimit, center.Recent.Count);
        Assert.Equal("n24", center.Recent[0].Id);
        Assert.Equal("n5", center.Recent[^1].Id);
        center.Post(Item("n10", NoticeSeverity.Error, "again"), 100);
        Assert.Equal("n10", center.Recent[0].Id);
        Assert.Equal("again", center.Recent[0].Message);
        Assert.Single(center.Recent, item => item.Id == "n10");
    }

    [Fact]
    public void DismissedAndExpiredNoticesStayInTheRecentList()
    {
        var center = new NoticeCenter();
        center.Post(Item("a"), 0);
        center.Post(Item("b"), 0);
        Assert.True(center.Dismiss("a"));
        Assert.False(center.Dismiss("a"));
        center.Tick(10_000);
        Assert.Empty(center.Active);
        Assert.Equal(new[] { "b", "a" }, center.Recent.Select(item => item.Id));
        center.ClearRecent();
        Assert.Empty(center.Recent);
    }

    [Fact]
    public void ActiveStackIsLimitedAndDropsTheOldestNonErrorFirst()
    {
        var center = new NoticeCenter();
        center.Post(Item("err", NoticeSeverity.Error), 0);
        for (var i = 0; i < NoticeCenter.ActiveLimit + 2; i++) center.Post(Item("i" + i), 0);
        Assert.Equal(NoticeCenter.ActiveLimit, center.Active.Count);
        Assert.Contains(center.Active, item => item.Id == "err");                       // the error survives
        Assert.DoesNotContain(center.Active, item => item.Id == "i0");
        Assert.Equal("i" + (NoticeCenter.ActiveLimit + 1), center.Active[^1].Id);
    }

    [Fact]
    public void EmptyNoticeIsIgnoredAndMissingIdGetsOne()
    {
        var center = new NoticeCenter();
        Assert.False(center.Post(new NoticeItem("x", NoticeSeverity.Info, "  "), 0));
        Assert.Empty(center.Active);
        Assert.True(center.Post(new NoticeItem("", NoticeSeverity.Info, "hello"), 0));
        Assert.True(center.Post(new NoticeItem("", NoticeSeverity.Info, "hello"), 0));
        Assert.Equal(2, center.Active.Count);                                           // two anonymous notices do not collapse into one
        Assert.NotEqual(center.Active[0].Id, center.Active[1].Id);
    }

    [Fact]
    public void ChangedIsRaisedForEveryRealChange()
    {
        var center = new NoticeCenter();
        var raised = 0;
        center.Changed += () => raised++;
        center.Post(Item("a"), 0);
        center.Post(Item("a"), 1);
        center.Dismiss("a");
        center.Dismiss("a");        // nothing to dismiss
        center.Tick(100);           // nothing due
        Assert.Equal(3, raised);
    }
}
