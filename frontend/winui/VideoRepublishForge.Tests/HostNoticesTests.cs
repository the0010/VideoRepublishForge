using System.Text.Json;
using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class HostNoticesTests
{
    private static JsonElement Json(string text) => JsonDocument.Parse(text).RootElement.Clone();

    [Fact]
    public void OnlyTheTwoHandOffEventsAreNotices()
    {
        Assert.True(HostNotices.IsNoticeEvent("speech.handoff"));
        Assert.True(HostNotices.IsNoticeEvent("online.notice"));
        Assert.False(HostNotices.IsNoticeEvent("speech.changed"));
        Assert.False(HostNotices.IsNoticeEvent(null));
        Assert.Null(HostNotices.FromEvent("speech.changed", Json("""{"message":"x"}""")));
    }

    [Fact]
    public void AnOldHostWithoutTheNewFieldsFallsBackToTheEarlierBehaviour()
    {
        var imported = HostNotices.FromEvent("speech.handoff", Json("""{"item_id":"i1","name":"a.mp4","message":"字幕已导入翻译工作台。","imported":true,"started":false}"""))!;
        Assert.Equal(NoticeSeverity.Success, imported.Severity);
        Assert.Equal("a.mp4：字幕已导入翻译工作台。", imported.Message);
        Assert.Equal("speech.handoff:i1", imported.Id);
        Assert.Null(imported.Action);

        var refused = HostNotices.FromEvent("online.notice", Json("""{"task_id":"t9","title":"视频","message":"未导入翻译工作台：文件为空","imported":false}"""))!;
        Assert.Equal(NoticeSeverity.Warning, refused.Severity);
        Assert.Equal("online.notice:t9", refused.Id);
        Assert.Equal("在线视频", refused.Title);
    }

    [Fact]
    public void TheHostFieldsDecideSeverityIdPageAndTheCostSentence()
    {
        string? went = null;
        var notice = HostNotices.FromEvent("speech.handoff",
            Json("""{"item_id":"i1","name":"a.mp4","message":"字幕已导入翻译工作台并开始翻译。","imported":true,"started":true,"severity":"info","page":"translation","id":"speech.handoff:i1:2","cost":true}"""),
            page => went = page)!;
        Assert.Equal(NoticeSeverity.Info, notice.Severity);
        Assert.Equal("speech.handoff:i1:2", notice.Id);
        Assert.EndsWith(HostNotices.CostSentence, notice.Message);
        Assert.Equal("打开翻译页", notice.ActionText);
        notice.Action!();
        Assert.Equal("translation", went);
    }

    [Fact]
    public void TheCostSentenceIsNotRepeatedWhenTheMessageAlreadyMentionsCost()
    {
        var notice = HostNotices.FromEvent("speech.handoff", Json("""{"name":"a","message":"已开始翻译，可能产生费用。","imported":true,"cost":true}"""))!;
        Assert.Equal("a：已开始翻译，可能产生费用。", notice.Message);
    }

    [Fact]
    public void AnAutomaticPageSwitchAlreadyShowedThePageSoThereIsNoGoToButton()
    {
        var notice = HostNotices.FromEvent("online.notice",
            Json("""{"task_id":"t1","title":"v","message":"完成","imported":true,"page":"translation","navigate":"translation"}"""), _ => { })!;
        Assert.Null(notice.Action);
        Assert.Null(notice.ActionText);
    }

    [Fact]
    public void AnUnknownPageGivesNoButtonAndAnUnknownSeverityFallsBack()
    {
        var notice = HostNotices.FromEvent("speech.handoff", Json("""{"name":"a","message":"m","imported":false,"page":"elsewhere","severity":"loud"}"""), _ => { })!;
        Assert.Null(notice.Action);
        Assert.Equal(NoticeSeverity.Warning, notice.Severity);
        Assert.Equal(NoticeSeverity.Error, HostNotices.ParseSeverity("error", NoticeSeverity.Info));
    }

    [Fact]
    public void WithoutAnyKeyTheTextIsTheIdSoTheSameSentenceIsOneNotice()
    {
        var a = HostNotices.FromEvent("speech.handoff", Json("""{"message":"同一句话","imported":true}"""))!;
        var b = HostNotices.FromEvent("speech.handoff", Json("""{"message":"同一句话","imported":true}"""))!;
        Assert.Equal(a.Id, b.Id);
    }

    [Fact]
    public void AnEmptyEventHasNothingToSay() => Assert.Null(HostNotices.FromEvent("online.notice", Json("""{"imported":true}""")));
}
