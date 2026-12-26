using VideoRepublishForge.Frontend.ViewModels;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>The wording and decisions of the submission workspace: layout modes, queue rows, form texts and the two-level category list.</summary>
public sealed class SubmissionRowsTests
{
    [Theory]
    [InlineData(400, SubmissionLayoutMode.Narrow)]
    [InlineData(759, SubmissionLayoutMode.Narrow)]
    [InlineData(760, SubmissionLayoutMode.Medium)]
    [InlineData(1039, SubmissionLayoutMode.Medium)]
    [InlineData(1040, SubmissionLayoutMode.Medium)]
    [InlineData(1159, SubmissionLayoutMode.Medium)]
    [InlineData(1160, SubmissionLayoutMode.Medium)]
    [InlineData(1164, SubmissionLayoutMode.Medium)]
    [InlineData(1165, SubmissionLayoutMode.Wide)]
    [InlineData(double.NaN, SubmissionLayoutMode.Wide)]
    public void LayoutModeFollowsTheWorkspaceWidth(double width, SubmissionLayoutMode expected)
    {
        Assert.Equal(expected, SubmissionLayout.ModeFor(width));
    }

    [Fact]
    public void OnlyEntriesBecomeADrawerAndTheQueueUsesTheRightArea()
    {
        Assert.True(SubmissionLayout.EntriesDocked(SubmissionLayoutMode.Medium));
        Assert.False(SubmissionLayout.EntriesDocked(SubmissionLayoutMode.Narrow));
        Assert.True(SubmissionLayout.QueueDocked(SubmissionLayoutMode.Wide));
        Assert.False(SubmissionLayout.QueueDocked(SubmissionLayoutMode.Medium));
        Assert.False(SubmissionLayout.QueueDocked(SubmissionLayoutMode.Narrow));
        Assert.True(SubmissionLayout.FormVisible(SubmissionLayoutMode.Wide, true));
        Assert.True(SubmissionLayout.QueueVisible(SubmissionLayoutMode.Wide, false));
        foreach (var mode in new[] { SubmissionLayoutMode.Medium, SubmissionLayoutMode.Narrow })
        {
            Assert.True(SubmissionLayout.FormVisible(mode, false));
            Assert.False(SubmissionLayout.QueueVisible(mode, false));
            Assert.False(SubmissionLayout.FormVisible(mode, true));
            Assert.True(SubmissionLayout.QueueVisible(mode, true));
        }
    }

    [Fact]
    public void QueueThresholdUsesTheRemainingRightArea()
    {
        Assert.Equal(SubmissionLayoutMode.Medium, SubmissionLayout.ModeFor(1160, 261));
        Assert.Equal(SubmissionLayoutMode.Wide, SubmissionLayout.ModeFor(1161, 261));
        Assert.Equal(SubmissionLayoutMode.Medium, SubmissionLayout.ModeFor(1164, 265));
        Assert.Equal(SubmissionLayoutMode.Wide, SubmissionLayout.ModeFor(1165, 265));
        Assert.Equal(SubmissionLayoutMode.Medium, SubmissionLayout.ModeFor(1259, 360));
        Assert.Equal(SubmissionLayoutMode.Wide, SubmissionLayout.ModeFor(1260, 360));
        Assert.Equal(SubmissionLayoutMode.Narrow, SubmissionLayout.ModeFor(759, 0));
    }

    [Fact]
    public void ByteSpeedAndTimeTextsLeaveOutWhatIsUnknown()
    {
        Assert.Equal("12.0 MB / 456.0 MB", SubmissionTaskText.ByteLine(12L << 20, 456L << 20));
        Assert.Equal("12.0 MB", SubmissionTaskText.ByteLine(12L << 20, null));
        Assert.Equal("12.0 MB", SubmissionTaskText.ByteLine(12L << 20, 0));
        Assert.Equal(string.Empty, SubmissionTaskText.ByteLine(null, 100));
        Assert.Equal(string.Empty, SubmissionTaskText.ByteLine(-1, 100));
        Assert.Equal("2.5 MB/s", SubmissionTaskText.FormatSpeed(2.5 * (1 << 20)));
        Assert.Equal(string.Empty, SubmissionTaskText.FormatSpeed(null));
        Assert.Equal(string.Empty, SubmissionTaskText.FormatSpeed(0));
        Assert.Equal(string.Empty, SubmissionTaskText.FormatSpeed(double.NaN));
        Assert.Equal("剩余 45 秒", SubmissionTaskText.FormatEta(45));
        Assert.Equal("剩余 3 分 12 秒", SubmissionTaskText.FormatEta(192));
        Assert.Equal("剩余 2 小时 5 分", SubmissionTaskText.FormatEta(2 * 3600 + 5 * 60 + 9));
        Assert.Equal(string.Empty, SubmissionTaskText.FormatEta(null));
        Assert.Equal(string.Empty, SubmissionTaskText.FormatEta(-3));
        Assert.Equal(string.Empty, SubmissionTaskText.FormatEta(double.PositiveInfinity));
    }

    [Fact]
    public void RunningLineJoinsStageBytesSpeedAndTime()
    {
        Assert.Equal("上传视频（2/5） · 42%", SubmissionTaskText.StageLine("上传视频", 42, 2, 5));
        Assert.Equal("上传视频 · 42%", SubmissionTaskText.StageLine("上传视频", 42));
        Assert.Equal("42%", SubmissionTaskText.StageLine("", 42));
        Assert.Equal("上传视频", SubmissionTaskText.StageLine("上传视频", null));
        Assert.Equal("上传视频 · 42% · 1.0 MB / 2.0 MB · 1.0 MB/s · 剩余 1 秒",
            SubmissionTaskText.ProgressLine(SubmissionTaskText.StageLine("上传视频", 42), "1.0 MB / 2.0 MB", "1.0 MB/s", "剩余 1 秒"));
        Assert.Equal("上传视频 · 42%", SubmissionTaskText.ProgressLine("上传视频 · 42%", "", "", ""));
    }

    [Fact]
    public void BarIsTheMovingOneOnlyWithoutAFraction()
    {
        Assert.Null(SubmissionTaskText.Percent(null, false));
        Assert.Null(SubmissionTaskText.Percent(50, true));
        Assert.Equal(100, SubmissionTaskText.Percent(140, false));
        Assert.Equal(0, SubmissionTaskText.Percent(-4, false));
        Assert.Equal("上传中 42%", SubmissionTaskText.BadgeText("上传中", "running", 42));
        Assert.Equal("排队中", SubmissionTaskText.BadgeText("排队中", "queued", 42));
    }

    [Fact]
    public void SublineNamesWhatTheTaskIs()
    {
        Assert.Equal("自制 · 游戏 / 单机游戏 · a.mp4", SubmissionTaskText.Subline(1, "游戏 / 单机游戏", "a.mp4"));
        Assert.Equal("转载 · a.mp4", SubmissionTaskText.Subline(2, "", "a.mp4"));
        Assert.Equal("a.mp4", SubmissionTaskText.Subline(0, "", "a.mp4"));
    }

    [Fact]
    public void OnlyHttpsAddressesAreOpened()
    {
        Assert.True(SubmissionTaskText.IsSafeArchiveUrl("https://www.bilibili.com/video/BV1xx"));
        Assert.True(SubmissionTaskText.IsSafeArchiveUrl(SubmissionTaskText.CreatorCenterUrl));
        Assert.False(SubmissionTaskText.IsSafeArchiveUrl("http://www.bilibili.com/video/BV1xx"));
        Assert.False(SubmissionTaskText.IsSafeArchiveUrl("javascript:alert(1)"));
        Assert.False(SubmissionTaskText.IsSafeArchiveUrl("file:///C:/Windows/notepad.exe"));
        Assert.False(SubmissionTaskText.IsSafeArchiveUrl("https://user:pw@example.com/"));
        Assert.False(SubmissionTaskText.IsSafeArchiveUrl("BV1xx"));
        Assert.False(SubmissionTaskText.IsSafeArchiveUrl(""));
    }

    [Theory]
    [InlineData("running", false, true, false, false, false, TaskAction.Cancel)]
    [InlineData("queued", false, true, false, false, false, TaskAction.Cancel)]
    [InlineData("completed", false, false, false, true, false, TaskAction.OpenArchive)]
    [InlineData("completed", false, false, false, false, false, TaskAction.None)]
    [InlineData("failed", false, false, true, false, true, TaskAction.LoadBack)]
    [InlineData("failed", false, false, true, false, false, TaskAction.Resubmit)]         // a host without the load-back command
    [InlineData("cancelled", false, false, true, false, true, TaskAction.LoadBack)]
    [InlineData("failed", true, false, true, false, true, TaskAction.OpenCreatorCenter)]  // outcome unknown: check before anything is repeated
    [InlineData("failed", false, false, false, false, true, TaskAction.None)]
    public void InlineActionOfARow(string state, bool needsCheck, bool canCancel, bool canResubmit, bool hasUrl, bool canLoadBack, TaskAction expected)
    {
        Assert.Equal(expected, SubmissionTaskText.Primary(state, needsCheck, canCancel, canResubmit, hasUrl, canLoadBack));
    }

    [Fact]
    public void OverflowMenuHoldsTheOtherWaysAndRemoveComesLast()
    {
        var failed = SubmissionTaskText.Menu("failed", false, true, true, false, true, TaskAction.LoadBack);
        Assert.Equal(new[] { TaskAction.Details, TaskAction.Resubmit, TaskAction.Remove }, failed);
        var withoutHostCommand = SubmissionTaskText.Menu("failed", false, true, true, false, false, TaskAction.Resubmit);
        Assert.Equal(new[] { TaskAction.Details, TaskAction.Remove }, withoutHostCommand);
        var check = SubmissionTaskText.Menu("failed", true, true, true, false, true, TaskAction.OpenCreatorCenter, hasSuspectedUrl: true);
        Assert.Equal(new[] { TaskAction.Details, TaskAction.LoadBack, TaskAction.Resubmit, TaskAction.OpenSuspected, TaskAction.Remove }, check);
        Assert.Empty(SubmissionTaskText.Menu("running", false, false, false, false, false, TaskAction.Cancel));
        Assert.Equal(TaskAction.Remove, SubmissionTaskText.Menu("completed", false, false, true, true, false, TaskAction.OpenArchive)[^1]);
    }

    [Fact]
    public void QueueSummaryCountsOnlyWhatExists()
    {
        Assert.Equal(string.Empty, SubmissionTaskText.QueueSummary(0, 0, 0, 0, 0, 0, 0));
        Assert.Equal("共 5 项：上传中 1 · 排队 1 · 成功 2 · 待核对 1", SubmissionTaskText.QueueSummary(5, 1, 1, 2, 1, 0, 0));
        Assert.Equal("共 2 项：失败 1 · 已取消 1", SubmissionTaskText.QueueSummary(2, 0, 0, 0, 0, 1, 1));
        Assert.Equal("投稿队列 (3)", SubmissionTaskText.WithCount("投稿队列", 3));
        Assert.Equal("投稿队列", SubmissionTaskText.WithCount("投稿队列", 0));
    }

    [Fact]
    public void DraftSaveTimeReadsIsoTextAndUnixSeconds()
    {
        Assert.StartsWith("保存于 2026-", SubmissionTaskText.SavedAt("2026-10-31T09:30:00+00:00"));
        Assert.StartsWith("保存于 20", SubmissionTaskText.SavedAt("1792000000"));
        Assert.Equal(string.Empty, SubmissionTaskText.SavedAt(""));
        Assert.Equal(string.Empty, SubmissionTaskText.SavedAt("not a time"));
    }

    [Fact]
    public void EntryRowShowsTheFileNameOnlyWhenTheTitleIsSomethingElse()
    {
        Assert.Equal("我的视频", SubmissionEntryText.Title("我的视频", "a.mp4"));
        Assert.Equal("a.mp4", SubmissionEntryText.Subline("我的视频", "a.mp4"));
        Assert.Equal("a.mp4", SubmissionEntryText.Title("  ", "a.mp4"));
        Assert.Equal(string.Empty, SubmissionEntryText.Subline("", "a.mp4"));
        Assert.Equal((SubmissionEntryText.Status.Busy, "正在请求建议"), SubmissionEntryText.StatusOf(false, 2, true, false));
        Assert.Equal((SubmissionEntryText.Status.Warning, "待修正 2 项"), SubmissionEntryText.StatusOf(false, 2, false, true));
        Assert.Equal((SubmissionEntryText.Status.Info, "建议已就绪"), SubmissionEntryText.StatusOf(true, 0, false, true));
        Assert.Equal((SubmissionEntryText.Status.None, string.Empty), SubmissionEntryText.StatusOf(true, 0, false, false));
        Assert.Equal("稿件 (3)", SubmissionEntryText.Heading(3));
    }

    [Fact]
    public void FormTextsNameTheLimitsAndTheProblem()
    {
        Assert.Equal("12/80", SubmissionFormText.TitleCount(12, 80));
        Assert.Equal("90/80（超出上限）", SubmissionFormText.TitleCount(90, 80));
        Assert.Equal("5/2000（不含空白）", SubmissionFormText.DescriptionCount(5, 2000));
        Assert.Equal("3/10 个标签", SubmissionFormText.TagCount(3, 10));
        Assert.Equal("11/10 个标签（超出上限）", SubmissionFormText.TagCount(11, 10));
        Assert.Equal("3 项待修正（涉及 2 个字段）", SubmissionFormText.IssueSummary(3, 2));
        Assert.Equal(string.Empty, SubmissionFormText.IssueSummary(0, 0));
        Assert.Equal("暂不能投稿", SubmissionFormText.SubmitState(1, 0, true));
        Assert.Equal("可以投稿", SubmissionFormText.SubmitState(0, 0, true));
        Assert.Equal("可以投稿（2 条提示）", SubmissionFormText.SubmitState(0, 2, true));
        Assert.Equal(string.Empty, SubmissionFormText.SubmitState(0, 0, false));
    }

    [Fact]
    public void TagsAreParsedLikeTheHostParsesThem()
    {
        Assert.Equal(new[] { "游戏", "单机", "实况" }, SubmissionFormText.ParseTags("游戏，单机, 实况 ,,"));
        Assert.Equal(new[] { "a", "b" }, SubmissionFormText.ParseTags("a, b, a"));
        Assert.Empty(SubmissionFormText.ParseTags("  "));
        Assert.Equal("a, c", SubmissionFormText.RemoveTag("a, b, c", "b"));
        Assert.Equal("a, b, c", SubmissionFormText.JoinTags(new[] { "a", "b", "c" }));
    }

    private static CategoryTree Tree() => CategoryTree.Build(new[]
    {
        CategoryTree.RowFrom(17, "单机游戏", "游戏 / 单机游戏", "游戏", "单机游戏", 4),
        CategoryTree.RowFrom(171, "电子竞技", "游戏 / 电子竞技", "游戏", "电子竞技", 4),
        CategoryTree.RowFrom(1, "动画", "动画", "动画", "", 1),        // a first-level category without children is its own parent
        CategoryTree.RowFrom(95, "数码", "科技 / 数码", null, null, 0), // an older host: only the label
    });

    [Fact]
    public void CategoriesAreGroupedByTheirParent()
    {
        var tree = Tree();
        Assert.Equal(new[] { "游戏", "动画", "科技" }, tree.Groups.Select(g => g.Name));
        Assert.Equal(2, tree.Groups[0].Rows.Count);
        Assert.False(tree.Groups[0].Standalone);
        Assert.True(tree.Groups[1].Standalone);                    // chosen by itself
        Assert.Equal(1, tree.Groups[1].Rows[0].Tid);
        Assert.Equal("数码", tree.Groups[2].Rows[0].ChildName);    // split from "科技 / 数码"
        var hit = tree.Locate(171);
        Assert.NotNull(hit);
        Assert.Equal("游戏", hit!.Value.Group.Name);
        Assert.Equal("电子竞技", hit.Value.Row.ChildName);
        Assert.Null(tree.Locate(999));
    }

    [Fact]
    public void ACategoryTheListNoLongerHasStaysVisibleAsCurrent()
    {
        var tree = Tree();
        Assert.Same(tree, tree.WithCurrent(17));                   // listed: unchanged
        Assert.Same(tree, tree.WithCurrent(0));
        var extended = tree.WithCurrent(999);
        Assert.Equal("当前分区", extended.Groups[0].Name);
        Assert.Equal("TID 999（当前）", extended.Locate(999)!.Value.Row.Label);
        Assert.Equal(4, extended.Groups.Count);
        Assert.Equal(3, tree.Groups.Count);                        // the host's list is not changed
    }

    [Fact]
    public void CategorySearchMatchesEveryWordInTheLabel()
    {
        var tree = Tree();
        Assert.Equal(new[] { 17 }, tree.Search("游戏 单机").Select(r => r.Tid));
        Assert.Equal(new[] { 17, 171 }, tree.Search("游戏").Select(r => r.Tid));
        Assert.Empty(tree.Search("  "));
        Assert.Empty(tree.Search("不存在"));
        Assert.Single(tree.Search("游戏", limit: 1));
    }
}
