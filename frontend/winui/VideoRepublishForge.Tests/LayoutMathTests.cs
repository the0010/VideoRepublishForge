using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class LayoutMathTests
{
    private static (double, double)[] Sizes(params double[] widths) => widths.Select(width => (width, 30.0)).ToArray();

    [Fact]
    public void ItemsThatFitStayOnOneLineWithTheSpacingBetweenThem()
    {
        var result = WrapLayout.Arrange(Sizes(100, 100, 100), 400, 8, 8);
        Assert.Equal(new[] { 0.0, 108, 216 }, result.Placements.Select(p => p.Main));
        Assert.All(result.Placements, p => Assert.Equal(0, p.Cross));
        Assert.Equal(316, result.MainExtent);
        Assert.Equal(30, result.CrossExtent);
    }

    [Fact]
    public void ANewLineStartsWhenTheNextItemDoesNotFit()
    {
        var result = WrapLayout.Arrange(Sizes(100, 100, 100), 250, 8, 8);
        Assert.Equal(new[] { 0.0, 108, 0 }, result.Placements.Select(p => p.Main));
        Assert.Equal(new[] { 0.0, 0, 38 }, result.Placements.Select(p => p.Cross));     // second line: 30 + 8
        Assert.Equal(208, result.MainExtent);
        Assert.Equal(68, result.CrossExtent);
    }

    [Fact]
    public void AnItemExactlyAsWideAsTheLineStillFits()
    {
        var result = WrapLayout.Arrange(Sizes(100, 100), 208, 8, 8);
        Assert.All(result.Placements, p => Assert.Equal(0, p.Cross));
    }

    [Fact]
    public void AnItemWiderThanTheLineSitsAloneOnItsOwnLine()
    {
        var result = WrapLayout.Arrange(Sizes(50, 500, 50), 200, 8, 8);
        Assert.Equal(new[] { 0.0, 38, 76 }, result.Placements.Select(p => p.Cross));
        Assert.Equal(500, result.MainExtent);
    }

    [Fact]
    public void UnlimitedWidthNeverWraps()
    {
        foreach (var available in new[] { double.PositiveInfinity, double.NaN })
        {
            var result = WrapLayout.Arrange(Sizes(300, 300, 300), available, 8, 8);
            Assert.All(result.Placements, p => Assert.Equal(0, p.Cross));
            Assert.Equal(916, result.MainExtent);
        }
    }

    [Fact]
    public void ALineIsAsTallAsItsTallestItemAndEveryItemKnowsItsLineHeight()
    {
        var sizes = new (double, double)[] { (100, 20), (100, 50), (100, 30) };
        var result = WrapLayout.Arrange(sizes, 220, 10, 6);        // 100 + 10 + 100 = 210 fits, the third wraps
        Assert.Equal(new[] { 50.0, 50, 30 }, result.Placements.Select(p => p.LineCross));
        Assert.Equal(56, result.Placements[2].Cross);               // 50 + 6
        Assert.Equal(86, result.CrossExtent);
    }

    [Fact]
    public void NothingToLayOutIsEmpty()
    {
        var result = WrapLayout.Arrange(Array.Empty<(double, double)>(), 300, 8, 8);
        Assert.Empty(result.Placements);
        Assert.Equal(0, result.MainExtent);
        Assert.Equal(0, result.CrossExtent);
    }

    [Theory]
    [InlineData(1200, StatusBarMode.Wide)]
    [InlineData(900, StatusBarMode.Wide)]
    [InlineData(899, StatusBarMode.Medium)]
    [InlineData(640, StatusBarMode.Medium)]
    [InlineData(639, StatusBarMode.Narrow)]
    [InlineData(300, StatusBarMode.Narrow)]
    public void StatusBarModeFollowsItsOwnWidth(double width, StatusBarMode expected) =>
        Assert.Equal(expected, LayoutMath.StatusBarModeFor(width));

    [Theory]
    [InlineData(700, false)]
    [InlineData(560, false)]
    [InlineData(559, true)]
    [InlineData(0, false)]            // not measured yet
    [InlineData(double.NaN, false)]
    public void SettingRowStacksOnlyWhenNarrow(double width, bool stacked)
    {
        Assert.Equal(stacked, LayoutMath.SettingRowStacked(width));
        Assert.Equal(stacked, LayoutMath.HeaderActionsBelow(width));
    }

    [Theory]
    [InlineData(568, true)]     // the content area at the 800 x 620 minimum window: the list folds into a box
    [InlineData(759, true)]
    [InlineData(760, false)]
    [InlineData(968, false)]
    [InlineData(0, false)]      // not measured yet
    [InlineData(double.NaN, false)]
    public void TheSettingsListFoldsIntoABoxUnderTheCompactWidth(double width, bool compact) =>
        Assert.Equal(compact, LayoutMath.SettingsNavCompact(width));
}
