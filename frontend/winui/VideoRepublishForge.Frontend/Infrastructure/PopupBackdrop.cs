using System.Runtime.CompilerServices;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;
using Microsoft.UI.Xaml.Media;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// System blur (DesktopAcrylic) behind the popup surfaces that the WinUI library paints with a plain fill: combo-box drop-downs, the
/// auto-suggest list, the number-box spin popup and plain flyouts, also inside a ContentDialog. Menus and command-bar flyouts already get
/// theirs from the library's own style (a SystemBackdrop on MenuFlyoutPresenter / CommandBarFlyoutCommandBar) and are not touched here;
/// tool tips and the content dialog itself stay opaque on purpose (docs/ui-design-guide.md).
///
/// Why not <c>Popup.SystemBackdrop</c> / <c>FlyoutBase.SystemBackdrop</c>: a popup backdrop only takes effect when it is set BEFORE the popup
/// opens and the popup is unconstrained, a combo-box popup wraps its border in an internal Canvas without a size (the backdrop then has no
/// area), and a plain Flyout cannot be reached by an implicit style, so every flyout in XAML and C# would need its own hook. Instead the
/// backdrop is an ordinary element (<see cref="SystemBackdropElement"/>) inserted INSIDE the popup surface, which works on a popup that is
/// already open and follows the surface's rounded corners:
/// <list type="number">
/// <item>The surface's Background moves into a second layer ABOVE the backdrop, so the order is backdrop, then the popup fill
/// (VrfPopupFillBrush, whose colour and Opacity <see cref="Appearance"/> sets: the "popup" group of <see cref="TokenGroups"/>), then the
/// content. The popup opacity setting therefore controls the fill exactly as it does for menus; at 100 % the fill is opaque, hides the
/// blur, and the backdrop is switched off (so is it while the system has transparency effects off or high contrast is on).</item>
/// <item>Both layers use the surface's inner corner radius (outer radius minus the border thickness) and reach the inner border edge with a
/// negative margin of the surface padding, so no square corner shows behind the rounded border.</item>
/// </list>
/// One scan per layout pass looks at the open popups of the window (<see cref="VisualTreeHelper.GetOpenPopupsForXamlRoot"/>), so popups
/// created in XAML, in C# or inside a dialog are all covered without a per-control hook. Only an allow-list is touched: a flyout
/// presenter, and the popup parts of a ComboBox, AutoSuggestBox or NumberBox. Nothing here writes settings or brush values.
/// </summary>
internal static class PopupBackdrop
{
    /// <summary>The palette brush every popup surface is aliased to in Themes/ControlMap.xaml.</summary>
    public const string FillKey = "VrfPopupFillBrush";

    /// <summary>Template part names of the popup surfaces in the WinAppSDK generic.xaml (tests/frontend_bridge checks them against it).</summary>
    public static readonly string[] SurfaceNames = { "PopupBorder", "SuggestionsContainer", "PopupContentRoot" };

    private sealed class Layers
    {
        public required SystemBackdropElement Backdrop { get; init; }
        public required Border Fill { get; init; }
    }

    private static readonly ConditionalWeakTable<FrameworkElement, Layers> Injected = new();
    private static bool _blurAvailable = true;
    private static bool _attached;

    /// <summary>Starts watching the open popups of <paramref name="window"/> (call once, after the root has loaded).</summary>
    public static void Attach(MainWindow window, FrameworkElement root)
    {
        if (_attached) return;
        _attached = true;
        RefreshAvailability();
        SystemAppearance.Changed += RefreshAvailability;
        root.LayoutUpdated += (_, _) => Scan(window, root);
    }

    /// <summary>The system "transparency effects" switch or high contrast changed: without effects the backdrop would paint a flat fallback.</summary>
    private static void RefreshAvailability() => _blurAvailable = !SystemAppearance.HighContrast && SystemAppearance.TransparencyEnabled;

    private static void Scan(MainWindow window, FrameworkElement root)
    {
        // SystemBackdrop access after the window closed is an access violation, not an exception: never scan then.
        if (window.IsClosed || root.XamlRoot is not { } xamlRoot) return;
        IReadOnlyList<Popup> popups;
        try { popups = VisualTreeHelper.GetOpenPopupsForXamlRoot(xamlRoot); }
        catch (Exception) { return; }
        foreach (var popup in popups)
        {
            // A popup that is being torn down can throw while its tree is read; it just gets no blur.
            try { Handle(popup, root.RequestedTheme); }
            catch (Exception) { }
        }
    }

    private static void Handle(Popup popup, ElementTheme theme)
    {
        // A popup tree is rooted outside the page and can keep the theme it was first themed with (a drop-down opened after a dark to
        // light switch stayed dark), so it is pinned to the root's explicit theme every pass; the surface's ActualThemeChanged then
        // refreshes the fill.
        if (popup.Child is FrameworkElement child && child.RequestedTheme != theme) child.RequestedTheme = theme;
        var surface = FindSurface(popup);
        if (surface is null) return;
        if (!Injected.TryGetValue(surface, out var layers))
        {
            layers = Inject(surface);
            if (layers is null) return;
            Injected.Add(surface, layers);
        }
        // The popup opacity setting at 100 % (no active background material) makes the fill opaque: the backdrop would only cost GPU time.
        var wanted = _blurAvailable && !IsOpaque(layers.Fill.Background) ? Visibility.Visible : Visibility.Collapsed;
        if (layers.Backdrop.Visibility != wanted) layers.Backdrop.Visibility = wanted;
    }

    private static bool IsOpaque(Brush? brush) => brush is SolidColorBrush solid && solid.Color.A == 255 && solid.Opacity >= 0.999;

    /// <summary>The element that carries the popup's fill and rounded corners, or null for popups that get no blur.</summary>
    private static FrameworkElement? FindSurface(Popup popup)
    {
        if (popup.Child is FlyoutPresenter presenter)
            return VisualTreeHelper.GetChildrenCount(presenter) > 0 ? VisualTreeHelper.GetChild(presenter, 0) as Border : null;
        if (popup.Child is null || !HasDropDownOwner(popup)) return null;
        return FindNamed(popup.Child, 0);
    }

    private static bool HasDropDownOwner(Popup popup)
    {
        for (DependencyObject? node = VisualTreeHelper.GetParent(popup); node is not null; node = VisualTreeHelper.GetParent(node))
            if (node is ComboBox or AutoSuggestBox or NumberBox) return true;
        return false;
    }

    private static FrameworkElement? FindNamed(DependencyObject node, int depth)
    {
        if (node is FrameworkElement element && Array.IndexOf(SurfaceNames, element.Name) >= 0) return element;
        if (depth > 4) return null;
        var count = VisualTreeHelper.GetChildrenCount(node);
        for (var i = 0; i < count; i++)
            if (FindNamed(VisualTreeHelper.GetChild(node, i), depth + 1) is { } found) return found;
        return null;
    }

    private static Layers? Inject(FrameworkElement surface)
    {
        Brush? fill;
        Thickness border, padding;
        CornerRadius outer;
        switch (surface)
        {
            case Border b: (fill, border, padding, outer) = (b.Background, b.BorderThickness, b.Padding, b.CornerRadius); break;
            case Grid g: (fill, border, padding, outer) = (g.Background, g.BorderThickness, g.Padding, g.CornerRadius); break;
            default: return null;
        }
        if (fill is null) return null;
        var line = Math.Max(Math.Max(border.Left, border.Top), Math.Max(border.Right, border.Bottom));
        var inner = new CornerRadius(
            Math.Max(0, outer.TopLeft - line), Math.Max(0, outer.TopRight - line),
            Math.Max(0, outer.BottomRight - line), Math.Max(0, outer.BottomLeft - line));
        var reach = new Thickness(-padding.Left, -padding.Top, -padding.Right, -padding.Bottom);
        var layers = new Layers
        {
            Backdrop = new SystemBackdropElement
            {
                SystemBackdrop = new DesktopAcrylicBackdrop(), CornerRadius = inner, Margin = reach, IsHitTestVisible = false,
                Visibility = Visibility.Collapsed,
            },
            Fill = new Border { Background = FillFor(surface, fill), CornerRadius = inner, Margin = reach, IsHitTestVisible = false },
        };
        foreach (var layer in new FrameworkElement[] { layers.Backdrop, layers.Fill })
            AutomationProperties.SetAccessibilityView(layer, Microsoft.UI.Xaml.Automation.Peers.AccessibilityView.Raw);

        if (surface is Border host)
        {
            var content = host.Child;
            host.Child = null;
            var stack = new Grid();
            stack.Children.Add(layers.Backdrop);
            stack.Children.Add(layers.Fill);
            if (content is not null) stack.Children.Add(content);
            host.Child = stack;
            host.Background = null;
        }
        else if (surface is Grid grid)
        {
            foreach (var layer in new FrameworkElement[] { layers.Backdrop, layers.Fill })
            {
                Grid.SetRowSpan(layer, Math.Max(1, grid.RowDefinitions.Count));
                Grid.SetColumnSpan(layer, Math.Max(1, grid.ColumnDefinitions.Count));
            }
            grid.Children.Insert(0, layers.Fill);
            grid.Children.Insert(0, layers.Backdrop);
            grid.Background = null;
        }
        // The surface's own Background was a theme resource that followed Light/Dark; the moved fill is looked up again on a theme change.
        surface.ActualThemeChanged += (_, _) => layers.Fill.Background = FillFor(surface, layers.Fill.Background);
        return layers;
    }

    private static Brush FillFor(FrameworkElement surface, Brush current)
    {
        if (SystemAppearance.HighContrast) return current;
        return TokenRegistry.Get(FillKey, surface.ActualTheme == ElementTheme.Dark ? "Dark" : "Light") ?? current;
    }
}
