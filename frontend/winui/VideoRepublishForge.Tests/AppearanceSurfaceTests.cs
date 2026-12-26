using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>
/// W2 appearance core, pure parts: which brushes get which opacity (TokenGroups), the on-accent text rule, the derived accent tones,
/// the effective opacities, the title bar colours and the status text for the system overrides.
/// </summary>
public sealed class AppearanceSurfaceTests
{
    [Fact]
    public void NoBrushIsInTwoOpacityGroupsOrInAGroupAndTheOpaqueList()
    {
        var groups = new[] { TokenGroups.Surface, TokenGroups.Control, TokenGroups.AccentFill, TokenGroups.Popup, TokenGroups.AlwaysOpaque };
        var all = groups.SelectMany(group => group).ToList();
        Assert.Equal(all.Count, all.Distinct().Count());
        Assert.All(all, key => Assert.StartsWith("Vrf", key));
        Assert.All(all, key => Assert.EndsWith("Brush", key));
    }

    [Theory]
    [InlineData("VrfTextBrush")]
    [InlineData("VrfMutedBrush")]
    [InlineData("VrfLineBrush")]
    [InlineData("VrfAccentBrush")]
    [InlineData("VrfOnAccentBrush")]
    [InlineData("VrfDangerBrush")]
    [InlineData("VrfDialogFillBrush")]
    [InlineData("VrfStateRunningFgBrush")]
    public void TextIconLineAndMarkBrushesNeverReceiveAnOpacity(string key)
    {
        Assert.Contains(key, TokenGroups.AlwaysOpaque);
        Assert.DoesNotContain(key, TokenGroups.Surface.Concat(TokenGroups.Control).Concat(TokenGroups.AccentFill).Concat(TokenGroups.Popup));
    }

    [Fact]
    public void HoverPressedDisabledSelectedAndBadgeFillsFollowTheControlOpacity()
    {
        foreach (var key in new[]
        {
            "VrfControlFillBrush", "VrfControlFillHoverBrush", "VrfControlFillPressedBrush", "VrfControlFillDisabledBrush",
            "VrfSelectedFillBrush", "VrfHoverFillBrush", "VrfPaneRowSelectedBrush", "VrfPaneRowHoverBrush",
            "VrfStateNeutralBgBrush", "VrfStateFailedBgBrush", "VrfDangerSoftBrush", "VrfAccentSoftBrush",
        })
            Assert.Contains(key, TokenGroups.Control);
        Assert.Contains("VrfSurfaceBrush", TokenGroups.Surface);
        Assert.Contains("VrfSidebarBrush", TokenGroups.Surface);
        Assert.Contains("VrfPopupFillBrush", TokenGroups.Popup);
    }

    [Fact]
    public void EveryPaletteBrushIsListedOnce()
    {
        var keys = TokenGroups.AllGroupKeys.ToList();
        Assert.Equal(keys.Count, keys.Distinct().Count());
        Assert.Contains("VrfAccentFillBrush", keys);
        Assert.Contains("VrfStateCompletedFgBrush", keys);
    }

    [Fact]
    public void WithoutAMaterialEveryLayerIsOpaque()
    {
        Assert.Equal(new AppearanceMath.Opacities(1, 1, 1, 1, 1), AppearanceMath.EffectiveOpacities(false, 10, 20, 0, 30));
    }

    [Theory]
    [InlineData(0, 0.0, 0.85)]
    [InlineData(50, 0.5, 0.85)]
    [InlineData(100, 1.0, 1.0)]
    public void ControlOpacityThreeStepsKeepTheAccentFillReadable(int control, double fill, double accentFill)
    {
        var o = AppearanceMath.EffectiveOpacities(true, 50, 70, control, 85);
        Assert.Equal(fill, o.Control, 6);
        Assert.Equal(accentFill, o.AccentFill, 6);
        Assert.Equal(0.5, o.Scrim, 6);
        Assert.Equal(0.7, o.Surface, 6);
        Assert.Equal(0.85, o.Popup, 6);
    }

    [Fact]
    public void OpacitiesAreClampedToTheValidRange()
    {
        var o = AppearanceMath.EffectiveOpacities(true, 150, -5, 400, 101);
        Assert.Equal((1.0, 0.0, 1.0, 1.0), (o.Scrim, o.Surface, o.Control, o.Popup));
    }

    [Fact]
    public void TextOnAccentFollowsTheQtRule()
    {
        Assert.Equal(((byte)0x17, (byte)0x19, (byte)0x1b), AppearanceMath.OnAccent((0xf1, 0x6b, 0x52)));   // coral: white would reach only 3.0
        Assert.Equal(((byte)255, (byte)255, (byte)255), AppearanceMath.OnAccent((0x1d, 0x3a, 0x8a)));      // dark blue
        Assert.Equal(((byte)0x17, (byte)0x19, (byte)0x1b), AppearanceMath.OnAccent((255, 255, 255)));
        Assert.Equal(((byte)255, (byte)255, (byte)255), AppearanceMath.OnAccent((0, 0, 0)));
    }

    [Fact]
    public void TextOnAccentReachesFourPointFiveForTheSixPresetsAndExtremes()
    {
        var accents = new (byte, byte, byte)[]
        {
            (0xf1, 0x6b, 0x52), (0x6b, 0x9f, 0xf8), (0x54, 0xbc, 0xae), (0x62, 0xb8, 0x80), (0xb2, 0x8a, 0xfa), (0xee, 0x8b, 0xaa),
            (0, 0, 0), (255, 255, 255), (0x01, 0x01, 0x40), (0xff, 0xff, 0xe0),
        };
        foreach (var accent in accents)
            Assert.True(AppearanceMath.ContrastRatio(AppearanceMath.OnAccent(accent), accent) >= 4.5, AppearanceMath.ToHex(accent));
    }

    [Fact]
    public void ContrastRatioIsTheWcagFormula()
    {
        Assert.Equal(21.0, AppearanceMath.ContrastRatio((0, 0, 0), (255, 255, 255)), 3);
        Assert.Equal(1.0, AppearanceMath.ContrastRatio((10, 20, 30), (10, 20, 30)), 6);
    }

    [Fact]
    public void SoftAccentIsTheSurfaceMixedWithTheAccent()
    {
        // Same numbers as the palette defaults for the default accent (Palette.xaml VrfAccentSoftBrush).
        Assert.Equal("#fef1eb", AppearanceMath.ToHex(AppearanceMath.AccentSoft((0xf1, 0x6b, 0x52), dark: false)));
        Assert.Equal("#3d2e2d", AppearanceMath.ToHex(AppearanceMath.AccentSoft((0xf1, 0x6b, 0x52), dark: true)));
        Assert.Equal(((byte)10, (byte)20, (byte)30), AppearanceMath.Mix((10, 20, 30), (200, 100, 0), 0));
        Assert.Equal(((byte)200, (byte)100, (byte)0), AppearanceMath.Mix((10, 20, 30), (200, 100, 0), 1));
    }

    [Theory]
    [InlineData(255, 255, 255, true)]
    [InlineData(0, 0, 0, false)]
    [InlineData(0x24, 0x26, 0x28, false)]
    [InlineData(0xf3, 0xf2, 0xee, true)]
    public void SystemBackgroundColourTellsLightFromDark(int r, int g, int b, bool light) =>
        Assert.Equal(light, AppearanceMath.IsLightColor((byte)r, (byte)g, (byte)b));

    [Fact]
    public void ColorRefIsBlueGreenRed()
    {
        Assert.Equal(0x1e1c1b, AppearanceMath.ToColorRef((0x1b, 0x1c, 0x1e)));
        Assert.Equal(0xeef2f3, AppearanceMath.ToColorRef((0xf3, 0xf2, 0xee)));
    }

    [Fact]
    public void TitleBarColoursFollowThePageTokens()
    {
        var light = AppearanceMath.TitleBar(dark: false, acrylicActive: false, highContrast: false);
        Assert.Equal(new AppearanceMath.TitleBarColors(0xeef2f3, 0x232320, 0xeef2f3), light);
        var dark = AppearanceMath.TitleBar(dark: true, acrylicActive: false, highContrast: false);
        Assert.Equal(new AppearanceMath.TitleBarColors(0x1e1c1b, 0xe7ecec, 0x1e1c1b), dark);
    }

    [Fact]
    public void TitleBarCaptionStaysTheSystemDefaultUnderAcrylicAndEverythingUnderHighContrast()
    {
        var acrylic = AppearanceMath.TitleBar(dark: true, acrylicActive: true, highContrast: false);
        Assert.Equal(AppearanceMath.DwmColorDefault, acrylic.Caption);
        Assert.NotEqual(AppearanceMath.DwmColorDefault, acrylic.Text);
        var contrast = AppearanceMath.TitleBar(dark: false, acrylicActive: false, highContrast: true);
        Assert.Equal(new AppearanceMath.TitleBarColors(AppearanceMath.DwmColorDefault, AppearanceMath.DwmColorDefault, AppearanceMath.DwmColorDefault), contrast);
    }

    [Theory]
    [InlineData(19045, false)]
    [InlineData(21999, false)]
    [InlineData(22000, true)]
    [InlineData(26200, true)]
    public void TitleBarColoursNeedWindowsEleven(int build, bool supported) => Assert.Equal(supported, AppearanceMath.SupportsTitleBarColors(build));

    [Fact]
    public void BackgroundStatusExplainsHighContrastAndSwitchedOffTransparency()
    {
        var contrast = AppearanceMath.DescribeBackground(true, "C:\\a.png", false, false, true, highContrast: true);
        Assert.Contains("高对比度", contrast);
        Assert.DoesNotContain("已生效", contrast);
        var off = AppearanceMath.DescribeBackground(true, "", false, false, true, transparencyOff: true);
        Assert.Contains("透明效果", off);
        Assert.Contains("纯色背景", off);
        // Disabled background effect keeps saying so, whatever the system state is.
        Assert.Contains("已关闭", AppearanceMath.DescribeBackground(false, "", false, false, true, highContrast: true, transparencyOff: true));
        // A loaded image does not depend on the transparency switch.
        Assert.Contains("图片背景已生效", AppearanceMath.DescribeBackground(true, "C:\\a.png", true, false, true, transparencyOff: true));
    }

    [Fact]
    public void ControlMapKeepsOneLiteralBrush() => Assert.Equal(new[] { "NavigationViewContentBackground" }, TokenGroups.LiteralControlMapKeys.ToArray());
}
