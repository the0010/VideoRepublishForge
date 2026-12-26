using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Markup;
using Microsoft.UI.Xaml.Media;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// The product line icons (the 16 outlines of the Qt <c>gui/line_icons.py</c>) as an <see cref="IconElement"/>, so they fit wherever a
/// NavigationViewItem, a button or a card expects an icon. WinUI cannot subclass IconElement (it has no accessible constructor), so this is
/// a factory: it returns a <see cref="PathIcon"/> that fills the outline of the stroke (<c>VrfLine&lt;Kind&gt;Outline</c> in Themes/Icons.xaml,
/// made from the same 1:1 stroke data by frontend/winui/branding/line_outlines.py with Qt's own stroker). The icon follows the Foreground of the
/// element it sits in, so it changes with the theme, hover, selection and the disabled state, like a stroke would.
/// The geometry always spans the full 24 x 24 grid, so every icon is scaled the same way to the requested size.
/// </summary>
public static class LineIcon
{
    /// <summary>The grid the outlines are drawn on (the Qt icons are 24 x 24).</summary>
    public const double Grid = 24;

    /// <summary>A line icon of <paramref name="size"/> device-independent pixels (18 in the navigation, 22 on a component card, 40 on an empty state).</summary>
    public static PathIcon Create(LineIconKind kind, double size = 18)
    {
        var data = (string)Application.Current.Resources[$"VrfLine{kind}Outline"];
        var geometry = (Geometry)XamlBindingHelper.ConvertValue(typeof(Geometry), data);
        // A PathIcon draws its geometry at its own scale (it neither stretches nor clips to the box), so the 24 unit grid is scaled to the size here.
        var scale = size / Grid;
        geometry.Transform = new ScaleTransform { ScaleX = scale, ScaleY = scale };
        var icon = new PathIcon { Data = geometry, Width = size, Height = size };
        // The icon is decoration: the item, button or card next to it carries the name.
        AutomationProperties.SetAccessibilityView(icon, Microsoft.UI.Xaml.Automation.Peers.AccessibilityView.Raw);
        return icon;
    }

    /// <summary>The stroke path data of <paramref name="kind"/> (the 1:1 port), for a caller that draws a real stroke itself.</summary>
    public static string StrokeData(LineIconKind kind) => (string)Application.Current.Resources[$"VrfLine{kind}Data"];
}
