using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>Pure appearance and window-placement arithmetic (W01-W06): colours, scheme detection, saved window fit.</summary>
public sealed class AppearanceMathTests
{
    private static readonly AppearancePreset[] Presets =
    {
        new("soft", "柔和背景", "", 75, 85, 32),
        new("image", "图片背景", "", 35, 70, 32),
    };

    [Theory]
    [InlineData("#f16b52", 0xf1, 0x6b, 0x52)]
    [InlineData("#ABC", 0xaa, 0xbb, 0xcc)]
    public void HexColoursParseInBothForms(string text, int r, int g, int b)
    {
        Assert.True(AppearanceMath.TryParseHex(text, out var rgb));
        Assert.Equal(((byte)r, (byte)g, (byte)b), rgb);
    }

    [Theory]
    [InlineData("")]
    [InlineData("red")]
    [InlineData("#12345")]
    [InlineData("#gggggg")]
    [InlineData("f16b52")]
    public void InvalidColoursAreRejected(string text) => Assert.False(AppearanceMath.TryParseHex(text, out _));

    [Fact]
    public void TextOnAccentFollowsContrast()
    {
        Assert.True(AppearanceMath.PrefersDarkTextOn((0xf1, 0x6b, 0x52)));   // the default coral accent
        Assert.False(AppearanceMath.PrefersDarkTextOn((0x1d, 0x3a, 0x8a)));  // a dark blue
        Assert.True(AppearanceMath.PrefersDarkTextOn((255, 255, 255)));
        Assert.False(AppearanceMath.PrefersDarkTextOn((0, 0, 0)));
    }

    [Fact]
    public void HexRoundTripsAndAlphaIsClamped()
    {
        Assert.Equal("#f16b52", AppearanceMath.ToHex((0xf1, 0x6b, 0x52)));
        Assert.Equal(255, AppearanceMath.ScaleAlpha(2));
        Assert.Equal(0, AppearanceMath.ScaleAlpha(-1));
        Assert.Equal(230, AppearanceMath.ScaleAlpha(0.9));
    }

    [Fact]
    public void SchemeIsDetectedLikeTheQtSettingsPage()
    {
        Assert.Equal("focus", Detect(false, 75, 85, 100, 32, true));
        Assert.Equal("soft", Detect(true, 75, 85, 100, 32, false));
        Assert.Equal("custom", Detect(true, 75, 85, 90, 32, false));   // control opacity touched
        Assert.Equal("custom", Detect(true, 35, 70, 100, 32, false));  // image preset needs an image
        Assert.Equal("image", Detect(true, 35, 70, 100, 32, true));
        Assert.Equal("custom", Detect(true, 10, 10, 100, 0, true));
    }

    private static string Detect(bool enabled, int background, int surface, int control, int blur, bool image) =>
        AppearanceMath.DetectScheme(enabled, background, surface, control, blur, image, Presets);

    [Fact]
    public void SavedWindowIsKeptOnlyWhenItIsReachable()
    {
        var screens = new List<(int X, int Y, int Width, int Height)> { (0, 0, 1920, 1040), (1920, 0, 1280, 1000) };
        Assert.Equal((100, 80, 1200, 850), AppearanceMath.FitSavedWindow(100, 80, 1200, 850, screens));
        Assert.Equal((2000, 40, 900, 700), AppearanceMath.FitSavedWindow(2000, 40, 900, 700, screens));           // second monitor
        Assert.Null(AppearanceMath.FitSavedWindow(5000, 80, 1200, 850, screens));                                  // monitor unplugged
        Assert.Null(AppearanceMath.FitSavedWindow(-1190, 0, 1200, 850, screens));                                  // only a sliver visible
        Assert.Null(AppearanceMath.FitSavedWindow(0, 0, 4000, 850, screens));                                      // wider than every screen
        Assert.Null(AppearanceMath.FitSavedWindow(0, 0, 100, 100, screens));                                       // below the minimum size
        Assert.Null(AppearanceMath.FitSavedWindow(0, 0, 900, 700, new List<(int, int, int, int)>()));
    }

    [Fact]
    public void MinimumWindowSizeIsTheQtMinimumScaledByDpiPlusTheFrame()
    {
        Assert.Equal((800, 620), (AppearanceMath.MinClientWidth, AppearanceMath.MinClientHeight));
        Assert.Equal((816, 659), AppearanceMath.MinOuterSize(1.0, 16, 39));
        Assert.Equal((1200 + 22, 930 + 47), AppearanceMath.MinOuterSize(1.5, 22, 47));
        Assert.Equal((1600, 1240), AppearanceMath.MinOuterSize(2.0, -5, -5));   // a nonsensical frame never shrinks the client minimum
    }

    [Fact]
    public void SavedWindowBelowTheProductMinimumIsDropped()
    {
        var screens = new List<(int X, int Y, int Width, int Height)> { (0, 0, 1920, 1040) };
        var (minWidth, minHeight) = AppearanceMath.MinOuterSize(1.0, 16, 39);
        Assert.Null(AppearanceMath.FitSavedWindow(0, 0, 700, 600, screens, minWidth, minHeight));
        Assert.Equal((0, 0, 816, 659), AppearanceMath.FitSavedWindow(0, 0, 816, 659, screens, minWidth, minHeight));
    }

    [Fact]
    public void QuickToggleCyclesDarkMicaDarkAcrylicLightMicaLightAcrylic()
    {
        var state = AppearanceMath.NextQuickState("auto", "legacy", true, true);
        Assert.Equal(("dark", "mica"), state);
        state = AppearanceMath.NextQuickState(state.Theme, state.Mode, true, true);
        Assert.Equal(("dark", "acrylic"), state);
        state = AppearanceMath.NextQuickState(state.Theme, state.Mode, true, true);
        Assert.Equal(("light", "mica"), state);
        state = AppearanceMath.NextQuickState(state.Theme, state.Mode, true, true);
        Assert.Equal(("light", "acrylic"), state);
        Assert.Equal(("dark", "mica"), AppearanceMath.NextQuickState(state.Theme, state.Mode, true, true));
        Assert.Equal(("dark", "mica"), AppearanceMath.NextQuickState("light", "image", true, true));
    }

    [Fact]
    public void QuickToggleSkipsMissingMaterialsAndFallsBackToDarkLight()
    {
        Assert.Equal(("light", "acrylic"), AppearanceMath.NextQuickState("dark", "acrylic", false, true));
        Assert.Equal(("light", "mica"), AppearanceMath.NextQuickState("dark", "mica", true, false));
        Assert.Equal(("light", "mica"), AppearanceMath.NextQuickState("dark", "mica", false, false));
        Assert.Equal(new[] { "mica", "acrylic" }, AppearanceMath.MaterialOrder("mica"));
        Assert.Equal(new[] { "acrylic" }, AppearanceMath.MaterialOrder("legacy"));
    }

    [Fact]
    public void BackgroundStatusSaysWhatIsActuallyInEffect()
    {
        Assert.Contains("已关闭", AppearanceMath.DescribeBackground(false, "", false, false, true));
        Assert.Contains("图片背景已生效", AppearanceMath.DescribeBackground(true, "C:\\a.png", true, false, true));
        Assert.Contains("缺失", AppearanceMath.DescribeBackground(true, "C:\\a.png", false, true, true));
        Assert.Contains("Acrylic 背景", AppearanceMath.DescribeBackground(true, "", false, true, true));
        Assert.Contains("不支持 Acrylic", AppearanceMath.DescribeBackground(true, "", false, false, false));
        Assert.Contains("未能启用", AppearanceMath.DescribeBackground(true, "", false, false, true));
        var pending = AppearanceMath.DescribeBackground(true, "C:\\a.png", false, true, true, imagePending: true);
        Assert.Contains("正在读取", pending);
        Assert.DoesNotContain("已生效", pending);
        Assert.DoesNotContain("缺失", pending);
    }
}
