using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class QueueTextTests
{
    [Fact]
    public void TheStartButtonSaysWhatItCovers()
    {
        Assert.Equal("开始转录（选中 2 个）", QueueText.SpeechStart(2, 5));
        Assert.Equal("开始转录（全部 5 个）", QueueText.SpeechStart(0, 5));
        Assert.Equal("开始转录", QueueText.SpeechStart(0, 0));
        Assert.Equal("生成字幕（选中 1 组）", QueueText.SpeechStart(1, 3, pairs: true));
        Assert.Equal("生成字幕（全部 3 组）", QueueText.SpeechStart(0, 3, pairs: true));
    }

    [Fact]
    public void ASelectionNamesHowManyRowsTheCommandReaches()
    {
        Assert.Equal("已选 3 项（可暂停 2 项）", QueueText.SelectionScope(3, 2, "暂停"));
        Assert.Equal("已选 1 项（可继续 0 项）", QueueText.SelectionScope(1, 0, "继续"));
        Assert.Equal("已选 2 项（可暂停 2 项）", QueueText.SelectionScope(2, 9, "暂停"));   // never more than the selection
        Assert.Equal(string.Empty, QueueText.SelectionScope(0, 0, "暂停"));
    }

    [Fact]
    public void TheQueueTabCarriesItsCount()
    {
        Assert.Equal("下载队列 (4)", QueueText.QueueTab(4));
        Assert.Equal("下载队列", QueueText.QueueTab(0));
    }

    [Fact]
    public void AParseBatchSaysHowFarItHasCome()
    {
        Assert.Equal("已解析 3 / 8", QueueText.ParseBatch(3, 8));
        Assert.Equal("已解析 8 / 8", QueueText.ParseBatch(9, 8));
        Assert.Equal(string.Empty, QueueText.ParseBatch(0, 0));
        Assert.Equal(37.5, QueueText.Percent(3, 8));
        Assert.Null(QueueText.Percent(0, 0));
    }

    [Fact]
    public void TheRunSummaryAndTheConfigurationLineAreStable()
    {
        Assert.Equal("转录中：完成 1，进行中 2，等待 3，失败 0", QueueText.RunSummary(false, false, 1, 2, 3, 0));
        Assert.Equal("生成字幕：完成 0，进行中 1，等待 0，失败 1", QueueText.RunSummary(false, true, 0, 1, 0, 1));
        Assert.StartsWith("正在停止", QueueText.RunSummary(true, false, 1, 2, 3, 4));
        Assert.Equal("Whisper.cpp · SRT · 自动语言 · 并行 2", QueueText.ConfigSummary("Whisper.cpp", "srt", "auto", 2));
        Assert.Equal("Qwen3-ASR · TXT · English", QueueText.ConfigSummary("Qwen3-ASR", "txt", "English", null));
        Assert.Equal("解析结果（3）", QueueText.ResultsHead(3));
        Assert.Equal("解析结果", QueueText.ResultsHead(0));
    }
}

public sealed class SpeechRowsTests
{
    [Fact]
    public void TheBadgeShowsThePercentOnlyWhileTheItemRuns()
    {
        Assert.Equal("转录中 40%", SpeechRows.BadgeText("转录中", "running", 40));
        Assert.Equal("检查组件 0%", SpeechRows.BadgeText("检查组件", "preflight", 0));
        Assert.Equal("转录中", SpeechRows.BadgeText("转录中", "running", null));
        Assert.Equal("完成", SpeechRows.BadgeText("完成", "done", 100));
        Assert.Equal("转录中 100%", SpeechRows.BadgeText("转录中", "running", 250));
    }

    [Fact]
    public void ABarIsShownWhileRunningAndMovesWhenThereIsNoFraction()
    {
        Assert.True(SpeechRows.ShowProgress("running") && SpeechRows.ShowProgress("preflight"));
        Assert.False(SpeechRows.ShowProgress("done") || SpeechRows.ShowProgress("waiting") || SpeechRows.ShowProgress("failed"));
        Assert.True(SpeechRows.Indeterminate("running", hasProgress: false));
        Assert.False(SpeechRows.Indeterminate("running", hasProgress: true));
        Assert.False(SpeechRows.Indeterminate("waiting", hasProgress: false));
    }

    [Fact]
    public void ARunningRowShowsItsStepAndAFinishedOneItsOutput()
    {
        Assert.Equal("识别语音 01:20 / 03:00",
            SpeechRows.Subline("transcribe", "running", "识别语音 01:20 / 03:00", "", "", "", "", @"D:\v\a.mp4", "", false));
        Assert.Equal("完成时旧文字", SpeechRows.Subline("transcribe", "running", "", "完成时旧文字", "", "", "", @"D:\v\a.mp4", "", false));
        Assert.Equal("输出：a.srt", SpeechRows.Subline("transcribe", "done", "", "", "", "", "", @"D:\v\a.mp4", @"D:\v\a.srt", false));
        Assert.Equal("输出：a.srt · 暂停自动导入：连续 12 条相同文本",
            SpeechRows.Subline("transcribe", "done", "", "", "", "暂停自动导入：连续 12 条相同文本", "", @"D:\v\a.mp4", @"D:\v\a.srt", false));
        Assert.Equal("输出：a.srt · 字幕已导入翻译工作台。",
            SpeechRows.Subline("transcribe", "done", "", "", "", "", "字幕已导入翻译工作台。", @"D:\v\a.mp4", @"D:\v\a.srt", false));
    }

    [Fact]
    public void AFailedRowHasNoSublineBecauseItsReasonHasItsOwnLine()
    {
        Assert.Equal(string.Empty, SpeechRows.Subline("transcribe", "failed", "", "模型未安装", "", "", "", @"D:\v\a.mp4", "", false));
        Assert.Equal("模型未安装", SpeechRows.FailureReason("failed", "模型未安装"));
        Assert.Equal(string.Empty, SpeechRows.FailureReason("done", "模型未安装"));
    }

    [Fact]
    public void AWaitingRowSaysWhereItComesFromAndPairsNameTheirText()
    {
        Assert.Equal(@"D:\video", SpeechRows.Subline("transcribe", "waiting", "", "", "", "", "", @"D:\video\a.mp4", "", false));
        Assert.Equal("文本：words.txt", SpeechRows.Subline("align", "waiting", "", "", "words.txt", "", "", @"D:\video\a.mp4", "", false));
        Assert.Equal("直接输出", SpeechRows.Subline("direct", "waiting", "", "", "", "", "", @"D:\video\a.srt", "", false));
        Assert.EndsWith(" · 监听导入", SpeechRows.Subline("transcribe", "waiting", "", "", "", "", "", @"D:\video\a.mp4", "", watched: true));
        Assert.Equal("监听导入", SpeechRows.Subline("transcribe", "failed", "", "", "", "", "", @"D:\video\a.mp4", "", watched: true));
    }

    [Fact]
    public void TheComponentPageIsOfferedOnlyOnAFailureThatNeedsAComponent()
    {
        Assert.True(SpeechRows.ShowComponentsAction("failed", "components", ""));
        Assert.True(SpeechRows.ShowComponentsAction("failed", "", "components_missing"));
        Assert.False(SpeechRows.ShowComponentsAction("failed", "", "process_exit"));
        Assert.False(SpeechRows.ShowComponentsAction("failed", "", ""));       // an older host: no button, the reason stays
        Assert.False(SpeechRows.ShowComponentsAction("running", "components", ""));
    }

    [Fact]
    public void ALongFolderIsShortenedInTheMiddleAndKeepsItsEnds()
    {
        const string folder = @"D:\Videos\Season01\Episodes\ExtendedCut\Subtitles";
        var shortened = SpeechRows.MiddleEllipsis(folder, 24);
        Assert.Equal(24, shortened.Length);
        Assert.StartsWith(@"D:\Videos", shortened);
        Assert.EndsWith("Subtitles", shortened);
        Assert.Contains("…", shortened);
        Assert.Equal(@"D:\short", SpeechRows.MiddleEllipsis(@"D:\short", 24));
        Assert.Equal(folder, SpeechRows.MiddleEllipsis(folder, 3));   // a limit too small to be useful leaves the text alone
    }

    [Fact]
    public void TheFullTextKeepsEverythingWithoutRepeats()
    {
        var text = SpeechRows.FullText("a.mp4", @"D:\v\a.mp4", "完成", "", "已回退原在线字幕", "", "已回退原在线字幕", @"D:\v\a.srt");
        Assert.Equal("a.mp4（完成）\nD:\\v\\a.mp4\n已回退原在线字幕\nD:\\v\\a.srt", text);
    }

    [Theory]
    [InlineData("ok", true, PreflightSeverity.Ok)]
    [InlineData("info", true, PreflightSeverity.Info)]
    [InlineData("warning", false, PreflightSeverity.Warning)]
    [InlineData("error", false, PreflightSeverity.Error)]
    [InlineData("", true, PreflightSeverity.Ok)]
    [InlineData("", false, PreflightSeverity.Error)]
    [InlineData("future", false, PreflightSeverity.Error)]
    public void ACheckMapsToItsSeverity(string severity, bool ok, PreflightSeverity expected)
    {
        Assert.Equal(expected, SpeechRows.Severity(severity, ok));
    }

    [Fact]
    public void TheWorstChecksSortFirstAndEachHasWordAndColour()
    {
        var order = new[] { PreflightSeverity.Ok, PreflightSeverity.Error, PreflightSeverity.Info, PreflightSeverity.Warning }
            .OrderBy(severity => severity).ToList();
        Assert.Equal(new[] { PreflightSeverity.Error, PreflightSeverity.Warning, PreflightSeverity.Info, PreflightSeverity.Ok }, order);
        Assert.Equal(BadgeKind.Failed, SpeechRows.PreflightBadge(PreflightSeverity.Error));
        Assert.Equal(BadgeKind.Paused, SpeechRows.PreflightBadge(PreflightSeverity.Warning));
        Assert.Equal(BadgeKind.Neutral, SpeechRows.PreflightBadge(PreflightSeverity.Info));
        Assert.Equal(BadgeKind.Completed, SpeechRows.PreflightBadge(PreflightSeverity.Ok));
        Assert.Equal("未通过", SpeechRows.PreflightLabel(PreflightSeverity.Error));
        Assert.Equal("通过", SpeechRows.PreflightLabel(PreflightSeverity.Ok));
        Assert.Equal("通过 3 · 提示 1 · 注意 1 · 未通过 2",
            SpeechRows.PreflightSummary(new[]
            {
                PreflightSeverity.Ok, PreflightSeverity.Ok, PreflightSeverity.Ok, PreflightSeverity.Info,
                PreflightSeverity.Warning, PreflightSeverity.Error, PreflightSeverity.Error,
            }));
        Assert.Equal(string.Empty, SpeechRows.PreflightSummary(Array.Empty<PreflightSeverity>()));
    }
}

public sealed class OnlineRowsTests
{
    [Theory]
    [InlineData(true, false, false, RowAction.Pause)]
    [InlineData(false, true, false, RowAction.Resume)]
    [InlineData(true, true, false, RowAction.Resume)]      // a paused task is continued first
    [InlineData(false, false, true, RowAction.Retry)]
    [InlineData(false, false, false, RowAction.None)]
    public void TheInlineActionFollowsWhatTheHostAllows(bool pause, bool resume, bool retry, RowAction expected)
    {
        Assert.Equal(expected, OnlineRows.Primary(pause, resume, retry));
    }

    [Fact]
    public void EveryInlineActionHasAWordAndAnIconThatExists()
    {
        foreach (var action in new[] { RowAction.Pause, RowAction.Resume, RowAction.Retry })
        {
            Assert.NotEmpty(OnlineRows.PrimaryText(action));
            Assert.True(IconMap.Contains(OnlineRows.PrimaryIcon(action)), action.ToString());
        }
        Assert.Equal(string.Empty, OnlineRows.PrimaryText(RowAction.None));
    }

    [Fact]
    public void SpeedAndTimeLeftAreOneLineAndFallBackToTheHostsSummary()
    {
        Assert.Equal("2.31 MiB/s · 剩余 3 分 20 秒", OnlineRows.SpeedLine("2.31 MiB/s", "3 分 20 秒", "下载中 · 40%"));
        Assert.Equal("2.31 MiB/s", OnlineRows.SpeedLine("2.31 MiB/s", "", "下载中"));
        Assert.Equal("下载中 · 40% · 正在估计剩余时间…", OnlineRows.SpeedLine("", "", "下载中 · 40% · 正在估计剩余时间…"));
    }

    [Theory]
    [InlineData("running", false, true)]
    [InlineData("paused", false, true)]
    [InlineData("queued", false, true)]
    [InlineData("suspended", false, false)]
    [InlineData("suspended", true, true)]
    [InlineData("failed", true, true)]
    [InlineData("cancelled", false, false)]
    [InlineData("completed", true, false)]
    public void TheBarStaysAfterAStopOrFailureWhenTheFractionIsKnown(string state, bool hasPercent, bool shown)
    {
        Assert.Equal(shown, OnlineRows.ShowProgress(state, hasPercent));
    }

    [Fact]
    public void ThePausedAndErrorColoursFollowTheState()
    {
        Assert.True(OnlineRows.ProgressPaused("paused") && OnlineRows.ProgressPaused("suspended"));
        Assert.False(OnlineRows.ProgressPaused("running"));
        Assert.True(OnlineRows.ProgressError("failed"));
        Assert.False(OnlineRows.ProgressError("cancelled"));
    }

    [Fact]
    public void TheDetailLinesKeepWhatIsKeptForResumingAndDropRepeats()
    {
        Assert.Equal("下载中 · 40%", OnlineRows.Detail("running", "下载中 · 40%", "", "", "", false));
        Assert.Equal("网络错误\n已保留 12.0 MB，可续传\n继续前会重新解析链接",
            OnlineRows.Detail("failed", "", "网络错误", "", "12.0 MB", true));
        Assert.Equal("已完成 · 视频已下载", OnlineRows.Detail("completed", "已完成 · 视频已下载", "", "已完成 · 视频已下载", "12.0 MB", true));
        Assert.Equal(string.Empty, OnlineRows.Detail("queued", "", "", "", "", false));
    }

    [Fact]
    public void RecoveryActionsHaveWordsAndOnlyKnownOnesAreRun()
    {
        Assert.Equal("不用 Cookie 重试", OnlineRows.RecoveryText("retry_without_cookies"));
        Assert.Equal("刷新 Cookie", OnlineRows.RecoveryText("refresh_cookies"));
        Assert.Equal("重新解析", OnlineRows.RecoveryText("reparse"));
        Assert.True(OnlineRows.IsKnownRecovery("reparse"));
        Assert.False(OnlineRows.IsKnownRecovery("format_disk"));
    }

    [Fact]
    public void TheFilterCountsMatchTheHostsGrouping()
    {
        var counts = new Dictionary<string, int> { ["running"] = 2, ["queued"] = 1, ["paused"] = 1, ["suspended"] = 3, ["failed"] = 1, ["completed"] = 4 };
        Assert.Equal(12, OnlineRows.FilterCount("all", counts));
        Assert.Equal(4, OnlineRows.FilterCount("paused", counts));        // paused includes the stopped, resumable ones
        Assert.Equal(2, OnlineRows.FilterCount("running", counts));
        Assert.Equal(0, OnlineRows.FilterCount("cancelled", counts));
        Assert.Equal("下载中 (2)", OnlineRows.FilterLabel("下载中", 2));
        Assert.Equal("已取消", OnlineRows.FilterLabel("已取消", 0));
    }
}
