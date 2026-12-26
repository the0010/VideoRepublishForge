using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>The keyboard rules and expand state of the settings navigation (the Qt tests/test_settings_navigation.py cases).</summary>
public sealed class SettingsNavModelTests
{
    private static SettingsNavModel Small()
    {
        var model = new SettingsNavModel();
        model.AddGroup("翻译");
        model.AddRoute("api", "模型与接口");
        model.AddRoute("translate", "翻译请求");
        model.AddGroup("应用", expanded: false);
        model.AddRoute("appearance", "外观");
        return model;
    }

    private static SettingsNavModel Tall()
    {
        var model = new SettingsNavModel();
        var number = 1;
        foreach (var (count, expanded) in new[] { (3, true), (5, false), (3, false) })
        {
            model.AddGroup($"分类{number}", expanded);
            for (var i = 0; i < count; i++) model.AddRoute($"r{number}-{i}", $"设置 {number}-{i}");
            number++;
        }
        return model;
    }

    [Fact]
    public void HeadersAreNotRoutesAndRoutesKeepTheirOrder()
    {
        var model = Small();
        Assert.Equal(new[] { "api", "translate", "appearance" }, model.AllRoutes.Select(route => route.Key));
        Assert.Null(model.CurrentRoute);
        Assert.Null(model.Route("翻译"));
        Assert.Throws<ArgumentException>(() => model.AddRoute("api", "again"));
        Assert.Throws<ArgumentException>(() => model.AddGroup("翻译"));
    }

    [Fact]
    public void SelectingARouteChangesItOnceAndOpensItsCategory()
    {
        var model = Small();
        var first = model.SelectRoute("appearance");
        Assert.Equal("appearance", first.SelectedRoute);
        Assert.True(model.IsExpanded("应用"));
        Assert.Contains(model.Group("应用")!, first.ExpandChanged);
        Assert.Equal("appearance", model.FocusTarget);
        var again = model.SelectRoute("appearance");
        Assert.Null(again.SelectedRoute);
        Assert.Empty(again.ExpandChanged);
        Assert.False(model.SelectRoute("nope").Handled);
    }

    [Fact]
    public void ArrowsHomeEndEnterAndSpaceWalkTheVisibleRows()
    {
        var model = Small();
        model.SelectRoute("api");
        Assert.Equal("api", model.FocusTarget);

        // Moving the focus along routes selects them; reaching a header moves the ring only.
        model.HandleKey(NavKey.Down);
        Assert.Equal(("translate", "translate"), (model.CurrentRoute, model.FocusTarget));
        model.HandleKey(NavKey.Down);
        Assert.Equal(("translate", "应用"), (model.CurrentRoute, model.FocusTarget));
        model.HandleKey(NavKey.Down);   // "应用" is closed: nothing below it
        Assert.Equal("应用", model.FocusTarget);

        // Right opens a closed header, then enters its first route.
        model.HandleKey(NavKey.Right);
        Assert.True(model.IsExpanded("应用"));
        Assert.Equal("translate", model.CurrentRoute);
        model.HandleKey(NavKey.Right);
        Assert.Equal(("appearance", "appearance"), (model.CurrentRoute, model.FocusTarget));

        // Left: a route goes back to its header (still open), a header closes, a closed header stays.
        model.HandleKey(NavKey.Left);
        Assert.Equal("应用", model.FocusTarget);
        Assert.True(model.IsExpanded("应用"));
        Assert.Equal("appearance", model.CurrentRoute);
        model.HandleKey(NavKey.Left);
        Assert.False(model.IsExpanded("应用"));
        model.HandleKey(NavKey.Left);
        Assert.False(model.IsExpanded("应用"));

        // Enter and Space toggle a header (not on auto-repeat).
        model.HandleKey(NavKey.Enter);
        Assert.True(model.IsExpanded("应用"));
        model.HandleKey(NavKey.Space);
        Assert.False(model.IsExpanded("应用"));
        model.HandleKey(NavKey.Enter, autoRepeat: true);
        Assert.False(model.IsExpanded("应用"));

        // Home / End walk the visible rows.
        model.HandleKey(NavKey.Home);
        Assert.Equal("翻译", model.FocusTarget);
        model.HandleKey(NavKey.Up);
        Assert.Equal("翻译", model.FocusTarget);
        model.HandleKey(NavKey.End);
        Assert.Equal("应用", model.FocusTarget);

        // Ctrl / Alt / Meta combinations belong to the page.
        var ignored = model.HandleKey(NavKey.Up, modified: true);
        Assert.False(ignored.Handled);
        Assert.Equal("应用", model.FocusTarget);

        // Enter on a route changes nothing.
        model.SelectRoute("translate");
        model.HandleKey(NavKey.Enter);
        Assert.Equal("translate", model.CurrentRoute);
        Assert.True(model.IsExpanded("翻译"));
    }

    [Fact]
    public void ClosingTheCategoryThatHoldsTheFocusMovesTheFocusToItsHeader()
    {
        var model = Small();
        model.SelectRoute("translate");
        Assert.Equal("translate", model.FocusTarget);
        var result = model.SetExpanded("翻译", false, reveal: false);
        Assert.Equal("翻译", model.FocusTarget);
        Assert.Equal(model.Group("翻译")!.Header, result.FocusRow);
        Assert.Equal("translate", model.CurrentRoute);          // the selection stays: the indicator sits on the header
        model.SetExpanded("翻译", true, reveal: true);
        Assert.Equal("翻译", model.FocusTarget);                 // the focus stays on the header; the indicator is back on the selected route
        Assert.Equal("translate", model.CurrentRoute);
    }

    [Fact]
    public void ADisabledRowIsSkippedByTheKeyboardAndByRouteSteps()
    {
        var model = Small();
        model.Route("translate")!.Enabled = false;
        model.SelectRoute("api");
        model.HandleKey(NavKey.Down);
        Assert.Equal("应用", model.FocusTarget);
        Assert.Equal("api", model.CurrentRoute);
        Assert.DoesNotContain(model.Route("translate"), model.NavigableRows());
    }

    [Fact]
    public void ControlPageKeysStepThroughRoutesAcrossCategoriesAndStopAtBothEnds()
    {
        var model = Small();
        Assert.False(model.MoveRoute(1).Handled);                 // nothing selected yet
        model.SelectRoute("api");
        Assert.False(model.MoveRoute(-1).Handled);
        Assert.Equal("translate", model.MoveRoute(1).SelectedRoute);
        var across = model.MoveRoute(1);
        Assert.Equal("appearance", across.SelectedRoute);
        Assert.True(model.IsExpanded("应用"));                      // the closed category opens for it
        Assert.False(model.MoveRoute(1).Handled);
        Assert.Equal("appearance", model.CurrentRoute);
    }

    [Fact]
    public void ClickingAHeaderTogglesItAndClickingARouteSelectsIt()
    {
        var model = Small();
        var header = model.Group("应用")!.Header;
        var open = model.Click(header);
        Assert.True(model.IsExpanded("应用"));
        Assert.Equal(header, open.FocusRow);
        model.Click(header);
        Assert.False(model.IsExpanded("应用"));
        Assert.Equal("api", model.Click(model.Route("api")!).SelectedRoute);
    }

    [Fact]
    public void GeometryUsesTheFixedRowHeightsAndFollowsOpenCategories()
    {
        var model = Tall();
        var header1 = model.Group("分类1")!.Header;
        Assert.Equal((SettingsNavModel.ContentPad, SettingsNavModel.ContentPad + 38), model.Extent(header1));
        var second = model.Route("r1-1")!;
        Assert.Equal((4 + 38 + 32, 4 + 38 + 64), model.Extent(second));
        // the second category is closed: its header comes straight after the first category and the spacing
        var header2 = model.Group("分类2")!.Header;
        Assert.Equal(4 + 38 + 3 * 32 + SettingsNavModel.GroupSpacing, model.Extent(header2).Top);
        var before = model.ContentHeight;
        model.SetExpanded("分类2", true, reveal: false);
        Assert.Equal(before + 5 * 32, model.ContentHeight);
        // a route of a closed category has no extent of its own: it sits at the header
        model.SetExpanded("分类3", false, reveal: false);
        Assert.Equal(model.Extent(model.Group("分类3")!.Header), model.Extent(model.Route("r3-1")!));
    }

    [Fact]
    public void SelectingARouteInAClosedCategoryOpensItAndAsksToScrollThereOnlyWhenNeeded()
    {
        var model = Tall();
        const double viewport = 160;
        var result = model.SelectRoute("r3-2");
        Assert.True(model.IsExpanded("分类3"));
        Assert.NotNull(result.Reveal);
        var target = model.ScrollTarget(result.Reveal!.Value, viewport, position: 0);
        Assert.NotNull(target);
        var (_, bottom) = model.Extent(model.Route("r3-2")!);
        Assert.True(target >= bottom - viewport - 0.01, "the last route ends up inside the view");
        Assert.Equal(model.ContentHeight - viewport, target!.Value, 6);   // the last row: scroll to the very end

        // already in view: no scroll
        var inView = model.ScrollTarget(new NavReveal(model.Route("r1-0")!, model.Route("r1-0")!), viewport, position: 0);
        Assert.Null(inView);
    }

    [Fact]
    public void RoutesNearTheStartOfACategoryBringItsHeaderAlong()
    {
        var model = Tall();
        model.SetExpanded("分类2", true, reveal: false);
        var early = model.SelectRoute("r2-1").Reveal!.Value;
        Assert.Equal(model.Group("分类2")!.Header, early.First);
        Assert.Equal(model.Route("r2-1"), early.Last);
        var late = model.SelectRoute("r2-4").Reveal!.Value;
        Assert.Equal(model.Route("r2-4"), late.First);
        // scrolling up to the first row goes to the very start
        var up = model.ScrollTarget(new NavReveal(model.Group("分类1")!.Header, model.Group("分类1")!.Header), 120, position: 300);
        Assert.Equal(0, up);
    }

    [Fact]
    public void ATallSpanKeepsItsLastRowInView()
    {
        var model = Tall();
        model.SetExpanded("分类2", true, reveal: false);
        var span = new NavReveal(model.Group("分类2")!.Header, model.Route("r2-4")!);
        var target = model.ScrollTarget(span, viewport: 100, position: 0);
        Assert.NotNull(target);
        var last = model.Extent(model.Route("r2-4")!);
        Assert.True(target <= last.Top + 0.01 && target >= last.Bottom - 100 - 0.01);
    }

    [Fact]
    public void RightOnAnOpenHeaderEntersTheFirstEnabledRoute()
    {
        var model = Small();
        model.Route("api")!.Enabled = false;
        model.HandleKey(NavKey.Home);
        Assert.Equal("翻译", model.FocusTarget);
        model.HandleKey(NavKey.Right);
        Assert.Equal("translate", model.CurrentRoute);
    }
}
