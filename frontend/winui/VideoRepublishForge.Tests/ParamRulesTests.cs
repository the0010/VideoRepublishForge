using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class ParamRulesTests
{
    private static readonly ParamCondition VadOn = new("vad_enabled", "true");
    private static readonly ParamCondition Srt = new("whisper_output_format", "srt");

    private static Func<string, string?> Values(params (string Key, string Value)[] known)
    {
        var map = known.ToDictionary(item => item.Key, item => item.Value);
        return key => map.TryGetValue(key, out var value) ? value : null;
    }

    [Fact]
    public void AnEntryWithoutConditionsIsAlwaysEnabled()
    {
        Assert.True(ParamRules.Holds(Array.Empty<ParamCondition>(), Values()));
    }

    [Fact]
    public void AllConditionsMustHold()
    {
        var conditions = new[] { Srt, new ParamCondition("repair_enabled", ParamRules.Text(true)) };
        Assert.True(ParamRules.Holds(conditions, Values(("whisper_output_format", "srt"), ("repair_enabled", "true"))));
        Assert.False(ParamRules.Holds(conditions, Values(("whisper_output_format", "vtt"), ("repair_enabled", "true"))));
        Assert.False(ParamRules.Holds(conditions, Values(("whisper_output_format", "srt"), ("repair_enabled", "false"))));
    }

    [Fact]
    public void ComparisonIgnoresCaseSoSwitchesAndDropDownsShareOneRule()
    {
        Assert.True(ParamRules.Holds(new[] { VadOn }, Values(("vad_enabled", "True"))));
        Assert.False(ParamRules.Holds(new[] { Srt }, Values(("whisper_output_format", "SRTX"))));
        Assert.True(ParamRules.Holds(new[] { Srt }, Values(("whisper_output_format", "SRT"))));
    }

    [Fact]
    public void AnUnknownValueNeverDisablesAField()
    {
        // The form cannot read the basic parameter (for example while the page is still loading): the entry stays usable.
        Assert.True(ParamRules.Holds(new[] { VadOn, Srt }, Values()));
        Assert.False(ParamRules.Holds(new[] { VadOn, Srt }, Values(("vad_enabled", "false"))));
    }

    [Theory]
    [InlineData(30, 25, 25)]     // target seconds follow the maximum seconds when that is lower
    [InlineData(30, 30, 30)]
    [InlineData(30, 40, 30)]     // a reference above the declared limit does not raise it
    public void TheLimitFollowsTheReferencedEntryDownwardsOnly(double declared, double reference, double expected)
    {
        Assert.Equal(expected, ParamRules.EffectiveMax(declared, reference));
    }

    [Fact]
    public void WithoutAReferenceTheDeclaredLimitStands()
    {
        Assert.Equal(30, ParamRules.EffectiveMax(30, null));
        Assert.Equal(30, ParamRules.EffectiveMax(30, double.NaN));
    }

    [Fact]
    public void ALowerLimitBringsTheValueDownButNeverUp()
    {
        Assert.Equal(10, ParamRules.Clamp(20, 1, 10));
        Assert.Equal(5, ParamRules.Clamp(5, 1, 10));
        Assert.Equal(1, ParamRules.Clamp(-3, 1, 10));
        Assert.True(double.IsNaN(ParamRules.Clamp(double.NaN, 1, 10)));
    }

    [Fact]
    public void TheZeroNoteIsShownOnlyForZero()
    {
        Assert.Equal("官方默认（32）", ParamRules.ZeroNote(0, "官方默认（32）"));
        Assert.Equal(string.Empty, ParamRules.ZeroNote(8, "官方默认（32）"));
        Assert.Equal(string.Empty, ParamRules.ZeroNote(0, null));
        Assert.Equal(string.Empty, ParamRules.ZeroNote(0, ""));
        Assert.Equal(string.Empty, ParamRules.ZeroNote(double.NaN, "官方默认（32）"));
    }

    [Fact]
    public void TheUnitJoinsTheNameForAScreenReader()
    {
        Assert.Equal("最短语音段（毫秒）", ParamRules.NameWithUnit("最短语音段", "毫秒"));
        Assert.Equal("计算线程", ParamRules.NameWithUnit("计算线程", null));
        Assert.Equal("计算线程", ParamRules.NameWithUnit("计算线程", ""));
    }

    [Theory]
    [InlineData(false, false, true)]    // nothing edited, nothing running: take what the host has
    [InlineData(true, false, false)]    // an unsaved edit is kept
    [InlineData(false, true, false)]    // a run shows the frozen values
    [InlineData(true, true, false)]
    public void ComingBackReloadsOnlyWhenNothingWouldBeLost(bool unsaved, bool running, bool reload)
    {
        Assert.Equal(reload, ParamRules.ShouldReload(unsaved, running));
    }

    [Fact]
    public void TheUnsavedCountIsSaidInWords()
    {
        Assert.Equal("有 3 项未保存的更改", ParamRules.UnsavedText(3));
        Assert.Equal("所有更改已保存", ParamRules.UnsavedText(0));
    }

    [Fact]
    public void ARejectedSettingNamesItsFieldThroughTheErrorActions()
    {
        var error = new BridgeProtocolException("invalid_setting", "计算线程：必须在 1 到 1024 之间。", new[] { "open_settings", "field:threads" });
        Assert.Equal("threads", error.Field);
        Assert.Equal(new[] { "open_settings", "field:threads" }, error.Actions);
        Assert.Null(new BridgeProtocolException("task_running", "转录进行中。").Field);
        Assert.Null(new BridgeProtocolException("x", "y", new[] { "field:" }).Field);
        Assert.Equal("b", new BridgeProtocolException("x", "y", new[] { "field:a", "field:b" }).Field);   // the host appends it last
    }
}
