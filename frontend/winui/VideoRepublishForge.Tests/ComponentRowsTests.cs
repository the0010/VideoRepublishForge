using System.Text.Json;
using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>The component row rules: one main button, the import / folder / details buttons of the Qt card, the consent banner, severity and badge, selector search.</summary>
public sealed class ComponentRowsTests
{
    private static ComponentFacts Idle() => new() { Id = "yt-dlp", Name = "yt-dlp", Phase = "idle", Resolution = "managed", Health = "available", HostSeverity = "ok" };

    [Fact]
    public void AnIdleComponentOffersCheckAsItsOnlyMainButton()
    {
        var plan = ComponentRows.Plan(Idle(), connected: true);
        Assert.Equal(RowPrimary.Check, plan.Primary);
        Assert.Equal("检查更新", plan.PrimaryLabel);
        Assert.False(plan.PrimaryAccent);
        Assert.False(plan.ShowConsentBanner);
        Assert.Equal(BadgeKind.Completed, plan.Badge);
    }

    [Theory]
    [InlineData("install", "", "安装")]
    [InlineData("update", "", "更新")]
    [InlineData("repair", "", "修复")]
    [InlineData("install_managed_copy", "", "安装托管副本")]
    [InlineData("update", "2026.01", "安装所选版本")]
    [InlineData("install", "2026.01", "安装所选版本")]
    public void ACheckedComponentOffersTheInstallActionAsTheAccentButton(string action, string requested, string label)
    {
        var plan = ComponentRows.Plan(Idle() with { Phase = "ready", PrimaryAction = action, RequestedVersion = requested }, connected: true);
        Assert.Equal(RowPrimary.Install, plan.Primary);
        Assert.Equal(label, plan.PrimaryLabel);
        Assert.True(plan.PrimaryAccent && plan.PrimaryEnabled);
    }

    [Fact]
    public void ReadyWithNothingToInstallStaysACheckButton()
    {
        var plan = ComponentRows.Plan(Idle() with { Phase = "ready", PrimaryAction = "check" }, connected: true);
        Assert.Equal(RowPrimary.Check, plan.Primary);
        Assert.False(plan.PrimaryAccent);
    }

    [Fact]
    public void ARunningOperationShowsCancelWhenItCanBeCancelledAndADisabledWordWhenNot()
    {
        var running = Idle() with { Phase = "downloading", Busy = true, Cancellable = true, HostSeverity = "info" };
        var plan = ComponentRows.Plan(running, connected: true);
        Assert.Equal((RowPrimary.Cancel, "取消", true), (plan.Primary, plan.PrimaryLabel, plan.PrimaryEnabled));
        Assert.False(plan.PrimaryAccent);
        Assert.Equal(BadgeKind.Running, plan.Badge);

        var committing = Idle() with { Phase = "installing", Busy = true, Cancellable = false };
        var locked = ComponentRows.Plan(committing, connected: true);
        Assert.False(locked.PrimaryEnabled);
        Assert.Equal("处理中…", locked.PrimaryLabel);
        Assert.False(locked.ImportEnabled);
    }

    [Theory]
    [InlineData("failed")]
    [InlineData("cancelled")]
    public void AFailedOrCancelledCheckOffersRetryInPlace(string phase)
    {
        var plan = ComponentRows.Plan(Idle() with { Phase = phase, Error = "网络不可用", HostSeverity = "error" }, connected: true);
        Assert.Equal((RowPrimary.RetryCheck, "重试检查"), (plan.Primary, plan.PrimaryLabel));
        Assert.Equal(BadgeKind.Failed, plan.Badge);
        Assert.Equal(ComponentSeverity.Error, plan.Severity);
    }

    [Fact]
    public void AnOfficialSourceThatFailedShowsTheBannerWithItsThreeChoicesAndNoMainButton()
    {
        var consent = Idle() with { Phase = "upstream_failed_awaiting_consent", AwaitingConsent = true, CanFallback = true, ConsentError = "超时", HostSeverity = "warn" };
        var plan = ComponentRows.Plan(consent, connected: true);
        Assert.True(plan.ShowConsentBanner);
        Assert.True(plan.ShowFallback);
        Assert.Equal(RowPrimary.None, plan.Primary);
        Assert.False(plan.ImportEnabled);                 // nothing else starts while the decision is open
        Assert.Equal(BadgeKind.Paused, plan.Badge);
        Assert.Equal("需要选择来源", plan.BadgeText);
        // no bundled fallback for this component: only "retry official" and "cancel"
        Assert.False(ComponentRows.Plan(consent with { CanFallback = false }, connected: true).ShowFallback);
        // the consent text is in the banner, not repeated in the summary
        Assert.DoesNotContain("超时", ComponentRows.SummaryLine(consent));
    }

    [Fact]
    public void NothingCanBeStartedWithoutAConnection()
    {
        var plan = ComponentRows.Plan(Idle(), connected: false);
        Assert.False(plan.PrimaryEnabled);
        var install = ComponentRows.Plan(Idle() with { Phase = "ready", PrimaryAction = "install" }, connected: false);
        Assert.False(install.PrimaryEnabled);
        Assert.False(install.ImportEnabled);
        Assert.False(install.VersionsEnabled);
    }

    [Fact]
    public void ImportIsAlwaysThereButUsableOnlyAfterACheckAndTheFolderButtonNeedsAPath()
    {
        // Qt shows the import button on every card and explains in its tool tip why it is disabled
        var plain = ComponentRows.Plan(Idle(), connected: true);
        Assert.False(plain.ImportEnabled || plain.ShowFolder);
        Assert.Contains("先检查组件", plain.ImportTip);
        var rich = ComponentRows.Plan(Idle() with { Phase = "ready", PrimaryAction = "install", ImportEnabled = true, HasPath = true }, connected: true);
        Assert.True(rich.ImportEnabled && rich.ShowFolder);
        Assert.Equal("导入已检查的离线制品", rich.ImportTip);
        // import needs a ready check
        Assert.False(ComponentRows.Plan(Idle() with { ImportEnabled = true }, connected: true).ImportEnabled);
        // and a connection
        Assert.False(ComponentRows.Plan(Idle() with { Phase = "ready", ImportEnabled = true }, connected: false).ImportEnabled);
    }

    [Theory]
    [InlineData("ok", ComponentSeverity.Ok, BadgeKind.Completed)]
    [InlineData("warn", ComponentSeverity.Warn, BadgeKind.Paused)]
    [InlineData("error", ComponentSeverity.Error, BadgeKind.Failed)]
    [InlineData("info", ComponentSeverity.Info, BadgeKind.Neutral)]
    public void TheHostSeverityDecidesTheBadge(string host, ComponentSeverity severity, BadgeKind badge)
    {
        var plan = ComponentRows.Plan(Idle() with { HostSeverity = host }, connected: true);
        Assert.Equal((severity, badge), (plan.Severity, plan.Badge));
    }

    [Fact]
    public void WithoutAHostSeverityTheSameDecisionIsMadeFromTheOtherFields()
    {
        ComponentFacts F() => Idle() with { HostSeverity = string.Empty };
        Assert.Equal(ComponentSeverity.Ok, ComponentRows.SeverityOf(F()));
        Assert.Equal(ComponentSeverity.Info, ComponentRows.SeverityOf(F() with { Resolution = string.Empty }));
        Assert.Equal(ComponentSeverity.Info, ComponentRows.SeverityOf(F() with { Resolution = "missing", Health = "missing" }));
        Assert.Equal(ComponentSeverity.Info, ComponentRows.SeverityOf(F() with { Busy = true, Phase = "downloading" }));
        Assert.Equal(ComponentSeverity.Warn, ComponentRows.SeverityOf(F() with { Disposition = "update_available" }));
        Assert.Equal(ComponentSeverity.Warn, ComponentRows.SeverityOf(F() with { AwaitingConsent = true, Error = "x" }));
        Assert.Equal(ComponentSeverity.Error, ComponentRows.SeverityOf(F() with { Phase = "failed" }));
        Assert.Equal(ComponentSeverity.Error, ComponentRows.SeverityOf(F() with { Health = "invalid" }));
        Assert.Equal(ComponentSeverity.Info, ComponentRows.ParseSeverity("something new"));
    }

    [Fact]
    public void ABusyInfoRowIsRunningNotNeutral()
    {
        Assert.Equal(BadgeKind.Running, ComponentRows.BadgeFor(ComponentSeverity.Info, busy: true));
        Assert.Equal(BadgeKind.Neutral, ComponentRows.BadgeFor(ComponentSeverity.Info, busy: false));
        Assert.Equal("未安装", ComponentRows.BadgeText(Idle() with { Resolution = "missing" }, ComponentSeverity.Info));
        Assert.Equal("检查中…", ComponentRows.BadgeText(Idle() with { Resolution = string.Empty }, ComponentSeverity.Info));
        Assert.Equal("已是最新", ComponentRows.BadgeText(Idle() with { Badge = "已是最新" }, ComponentSeverity.Ok));
    }

    [Fact]
    public void TheLinesNameVersionsSourceErrorAndSpeed()
    {
        var f = Idle() with
        {
            InstalledVersion = "1.0", AvailableVersion = "1.1", Source = "托管", CandidateSource = "官方来源", Phase = "ready",
            Error = "磁盘已满", SpeedBps = 2 * 1024 * 1024, EtaSeconds = 12.4, Summary = "发现可用更新", Status = "有可用更新",
        };
        Assert.Equal("已安装 1.0 · 可用 1.1 · 当前来源：托管 · 候选来源：官方来源", ComponentRows.VersionLine(f));
        Assert.Equal("发现可用更新 · 错误：磁盘已满 · 2.0 MB/s · 约剩 12 秒", ComponentRows.SummaryLine(f));
        Assert.DoesNotContain("候选来源", ComponentRows.VersionLine(f with { Phase = "idle" }));
        Assert.Equal("", ComponentRows.SummaryLine(Idle()));
        Assert.Equal("", ComponentRows.SummaryLine(Idle() with { Summary = "同状态", Status = "同状态" }));
    }

    [Fact]
    public void LastCheckedReadsAsNeverOrAClockTime()
    {
        Assert.Equal("尚未检查", ComponentRows.CheckedText(0));
        Assert.Equal("尚未检查", ComponentRows.CheckedText(-5));
        Assert.Equal("上次检查 10-31 09:15", ComponentRows.CheckedText(new DateTimeOffset(2026, 10, 31, 9, 15, 0, TimeSpan.Zero).ToUnixTimeSeconds(), TimeZoneInfo.Utc));
    }

    [Theory]
    [InlineData("yt-dlp", LineIconKind.Download)]
    [InlineData("ffmpeg", LineIconKind.Film)]
    [InlineData("deno", LineIconKind.Code)]
    [InlineData("pot-provider", LineIconKind.Link)]
    [InlineData("whisper-cpu", LineIconKind.Microphone)]
    [InlineData("whisper-cuda", LineIconKind.Chip)]
    [InlineData("whisper-vad:silero", LineIconKind.Wave)]
    [InlineData("whisper-model:base", LineIconKind.Wave)]
    [InlineData("speech-model:qwen", LineIconKind.Wave)]
    [InlineData("speech-runtime:qwen-transformers-4.57.6", LineIconKind.Download)]
    [InlineData("hunspell:en_US", LineIconKind.Book)]
    [InlineData("something-else", LineIconKind.Package)]
    public void EveryComponentHasTheQtIcon(string id, LineIconKind kind) => Assert.Equal(kind, ComponentRows.IconFor(id));

    [Fact]
    public void TheSelectorSearchMatchesEveryWordInNameIdOrDescriptionAndKeepsTheHostOrder()
    {
        var items = new[]
        {
            new ComponentFacts { Id = "hunspell:en_US", Name = "English (US)", Description = "美式英语词典" },
            new ComponentFacts { Id = "hunspell:en_GB", Name = "English (UK)", Description = "英式英语词典" },
            new ComponentFacts { Id = "hunspell:de_DE", Name = "Deutsch", Description = "德语词典" },
        };
        Assert.Equal(3, ComponentRows.Filter(items, "").Count);
        Assert.Equal(3, ComponentRows.Filter(items, null).Count);
        Assert.Equal(new[] { "hunspell:en_US", "hunspell:en_GB" }, ComponentRows.Filter(items, "english").Select(i => i.Id));
        Assert.Equal(new[] { "hunspell:en_GB" }, ComponentRows.Filter(items, "english uk").Select(i => i.Id));
        Assert.Equal(new[] { "hunspell:de_DE" }, ComponentRows.Filter(items, "de_de").Select(i => i.Id));
        Assert.Equal(new[] { "hunspell:de_DE" }, ComponentRows.Filter(items, "德语").Select(i => i.Id));
        Assert.Empty(ComponentRows.Filter(items, "français"));
        Assert.Single(ComponentRows.Filter(items, "", limit: 1));
    }

    [Fact]
    public void TheInstalledSummaryCountsHealthyEntries()
    {
        var items = new[]
        {
            new ComponentFacts { Id = "a", Health = "available" }, new ComponentFacts { Id = "b", Health = "missing" },
            new ComponentFacts { Id = "c", InstalledVersion = "1" },
        };
        Assert.Equal("已安装 2 / 3", ComponentRows.InstalledSummary(items));
        Assert.Equal("已安装 0 / 0", ComponentRows.InstalledSummary(Array.Empty<ComponentFacts>()));
    }

    [Fact]
    public void FactsAreReadFromTheHostItemAndTolerateMissingFields()
    {
        using var document = JsonDocument.Parse("""
            {"component_id":"ffmpeg","name":"FFmpeg","phase":"ready","primary_action":"update","severity":"warn","last_checked_at":1700000000.5,
             "path":"C:\\x","has_links":true,"progress":42.5,"eta_seconds":null,"awaiting_consent":false,"can_fallback":true}
            """);
        var facts = ComponentFacts.From(document.RootElement);
        Assert.Equal(("ffmpeg", "ready", "update", "warn"), (facts.Id, facts.Phase, facts.PrimaryAction, facts.HostSeverity));
        Assert.True(facts.HasPath && facts.HasLinks && facts.CanFallback);
        Assert.Equal(42.5, facts.Progress);
        Assert.Null(facts.EtaSeconds);
        Assert.Equal(1700000000.5, facts.LastCheckedAt);
        using var empty = JsonDocument.Parse("{}");
        var minimal = ComponentFacts.From(empty.RootElement);
        Assert.Equal(string.Empty, minimal.Id);
        Assert.Equal(0, minimal.LastCheckedAt);
    }
}
