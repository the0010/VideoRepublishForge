using System.Text.Json;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class SubmissionSubtitleStatusTests
{
    [Theory]
    [InlineData(2, 2, 0, "字幕已上传 2 条", BadgeKind.Completed)]
    [InlineData(0, 0, 0, "未附带字幕", BadgeKind.Neutral)]
    [InlineData(2, 0, 1, "字幕未上传成功", BadgeKind.NeedsCheck)]
    [InlineData(2, 1, 1, "字幕未全部成功（已上传 1 条）", BadgeKind.NeedsCheck)]
    [InlineData(2, 1, 0, "字幕未全部成功（已上传 1 条）", BadgeKind.NeedsCheck)]
    [InlineData(2, 2, 1, "字幕未全部成功（已上传 2 条）", BadgeKind.NeedsCheck)]
    [InlineData(1, 0, 0, "字幕未上传成功", BadgeKind.NeedsCheck)]
    public void CompletedVideoShowsItsIndependentSubtitleOutcome(int selected, int attached, int warnings, string text, BadgeKind kind)
    {
        using var payload = JsonDocument.Parse(JsonSerializer.Serialize(new
        {
            state = "completed", subtitles_selected = selected, subtitles_attached = attached, subtitle_warning_count = warnings,
        }));
        var status = SubmissionSubtitleStatus.From(payload.RootElement);
        Assert.Equal(text, status.Text);
        Assert.Equal(kind, status.Kind);
    }

    [Theory]
    [InlineData("queued")]
    [InlineData("running")]
    [InlineData("failed")]
    [InlineData("cancelled")]
    public void UnfinishedVideoDoesNotClaimASubtitleResult(string state)
    {
        using var payload = JsonDocument.Parse(JsonSerializer.Serialize(new { state, subtitles_selected = 2, subtitles_attached = 0 }));
        Assert.Empty(SubmissionSubtitleStatus.From(payload.RootElement).Text);
    }

    [Theory]
    [InlineData("{}", "", BadgeKind.Neutral)]
    [InlineData("{\"state\":\"completed\"}", "字幕上传结果未知", BadgeKind.NeedsCheck)]
    [InlineData("{\"state\":\"completed\",\"subtitles_attached\":1}", "字幕已上传 1 条", BadgeKind.Completed)]
    [InlineData("{\"state\":\"completed\",\"subtitles_attached\":1,\"warnings\":[\"分P失败\"]}", "字幕未全部成功（已上传 1 条）", BadgeKind.NeedsCheck)]
    [InlineData("{\"state\":\"completed\",\"subtitles_attached\":1,\"subtitle_warning_count\":0,\"warnings\":[\"分P失败\"]}", "字幕未全部成功（已上传 1 条）", BadgeKind.NeedsCheck)]
    public void OlderOrIncompleteSnapshotsNeverInventSuccessfulDelivery(string json, string text, BadgeKind kind)
    {
        using var payload = JsonDocument.Parse(json);
        var status = SubmissionSubtitleStatus.From(payload.RootElement);
        Assert.Equal(text, status.Text);
        Assert.Equal(kind, status.Kind);
    }
}
