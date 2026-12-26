using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>Which API controls a provider needs (the Qt form's conditional controls, driven by the host's provider kind).</summary>
public sealed class ProviderRulesTests
{
    [Theory]
    [InlineData("Codex (local)", "codex", true, "codex")]
    [InlineData("Codex (local-CC-Switch-compatible)", "codex", true, "codex")]
    [InlineData("OpenCode (local)", "opencode", true, "opencode")]
    [InlineData("OpenAI-Compatible", "compatible", false, "compatible")]
    [InlineData("LM Studio", "hosted", false, "hosted")]
    public void TheHostKindWins(string name, string kind, bool local, string expected) =>
        Assert.Equal(expected, ProviderRules.KindOf(name, kind, local));

    [Theory]
    [InlineData("Codex (local)", true, "codex")]
    [InlineData("Codex (local)", false, "codex")]
    [InlineData("Codex (local-CC-Switch-compatible)", false, "codex")]
    [InlineData("OpenCode (local)", true, "opencode")]
    [InlineData("Some CLI", true, "codex")]
    [InlineData("OpenAI-Compatible", false, "compatible")]
    [InlineData("OpenCode Zen", false, "compatible")]
    [InlineData("NVIDIA NIM", false, "compatible")]
    [InlineData("LM Studio", false, "hosted")]
    [InlineData("Brand New", false, "hosted")]
    public void AnOlderHostIsAnsweredFromTheNames(string name, bool local, string expected)
    {
        Assert.Equal(expected, ProviderRules.KindOf(name, null, local));
        Assert.Equal(expected, ProviderRules.KindOf(name, "", local));
        Assert.Equal(expected, ProviderRules.KindOf(name, "something new", local));
    }

    private static ApiVisibility Show(string provider, string kind, bool backup = false, string backupProvider = "", string backupKind = "") =>
        ProviderRules.Visibility(provider, kind, backup, backupProvider, backupKind.Length > 0 ? backupKind : kind);

    [Fact]
    public void ALocalCliProviderHidesTheAddressAndTheKey()
    {
        var codex = Show(ProviderRules.CodexProvider, "codex");
        Assert.False(codex.BaseUrl || codex.ApiKey || codex.Endpoint || codex.Temperature || codex.Schema);
        Assert.True(codex.Reasoning && codex.CodexPath && !codex.OpenCodePath);
        var opencode = Show("OpenCode (local)", "opencode");
        Assert.False(opencode.BaseUrl || opencode.ApiKey || opencode.Reasoning || opencode.CodexPath);
        Assert.True(opencode.OpenCodePath);
    }

    [Fact]
    public void ACompatibleEndpointShowsSchemaAndReasoningAndOnlyThePlainOneShowsTheRequestEndpoint()
    {
        var plain = Show("OpenAI-Compatible", "compatible");
        Assert.True(plain.BaseUrl && plain.ApiKey && plain.Endpoint && plain.Temperature && plain.Schema && plain.Reasoning);
        Assert.False(plain.CodexPath || plain.OpenCodePath);
        var zen = Show("OpenCode Zen", "compatible");
        Assert.True(zen.Schema && zen.Reasoning && !zen.Endpoint);
    }

    [Fact]
    public void AHostedServiceHasAnAddressAndAKeyButNothingExperimental()
    {
        var hosted = Show("LM Studio", "hosted");
        Assert.True(hosted.BaseUrl && hosted.ApiKey && hosted.Temperature);
        Assert.False(hosted.Schema || hosted.Reasoning || hosted.Endpoint || hosted.CodexPath);
    }

    [Fact]
    public void ABackupThatNeedsACliBringsItsControlsBackOnlyWhileItIsOn()
    {
        var off = ProviderRules.Visibility("OpenCode (local)", "opencode", false, "Codex (local)", "codex");
        Assert.False(off.Temperature || off.Reasoning || off.CodexPath);
        var on = ProviderRules.Visibility("OpenCode (local)", "opencode", true, "Codex (local)", "codex");
        Assert.True(on.Reasoning && on.CodexPath && on.OpenCodePath);
        Assert.False(on.Temperature);                      // the backup is a CLI too: still no temperature
        var hostedBackup = ProviderRules.Visibility("Codex (local)", "codex", true, "LM Studio", "hosted");
        Assert.True(hostedBackup.Temperature);
        Assert.True(hostedBackup.BackupBaseUrl && hostedBackup.BackupApiKey);
    }

    [Fact]
    public void BackupRowsFollowTheBackupProviderAndAnEmptyOneMeansTheMainProvider()
    {
        var localBackup = ProviderRules.Visibility("OpenAI-Compatible", "compatible", true, "Codex (local)", "codex");
        Assert.False(localBackup.BackupBaseUrl || localBackup.BackupApiKey || localBackup.BackupEndpoint);
        var same = ProviderRules.Visibility("OpenAI-Compatible", "compatible", true, "", "compatible");
        Assert.True(same.BackupBaseUrl && same.BackupApiKey && same.BackupEndpoint);
        var other = ProviderRules.Visibility("OpenAI-Compatible", "compatible", true, "NVIDIA NIM", "compatible");
        Assert.True(other.BackupBaseUrl && !other.BackupEndpoint);
    }

    [Theory]
    [InlineData("codex", "从 Codex 获取")]
    [InlineData("opencode", "从 OpenCode 获取")]
    [InlineData("compatible", "从服务器拉取")]
    [InlineData("hosted", "从服务器拉取")]
    public void TheFetchButtonNamesWhereTheModelsComeFrom(string kind, string label) => Assert.Equal(label, ProviderRules.FetchLabel(kind));
}
