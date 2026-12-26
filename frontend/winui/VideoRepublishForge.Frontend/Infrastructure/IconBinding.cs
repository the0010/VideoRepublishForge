using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using VideoRepublishForge.Frontend.Controls;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Puts an icon on a control by NAME, so no page names a <c>Symbol</c> or writes a code point:
/// <c>infra:IconBinding.Name="Save"</c> (a system glyph from <see cref="IconMap"/>; on a FontIcon it sets the glyph itself) or <c>infra:IconBinding.Line="Edit"</c> (a product line icon,
/// <see cref="LineIconKind"/>) on an AppBarButton, a menu item or a NavigationViewItem. From code, <see cref="Glyph"/> and
/// <see cref="Line"/> create the same icons.
/// </summary>
public static class IconBinding
{
    public static readonly DependencyProperty NameProperty = DependencyProperty.RegisterAttached(
        "Name", typeof(string), typeof(IconBinding), new PropertyMetadata(null, OnNameChanged));

    public static readonly DependencyProperty LineProperty = DependencyProperty.RegisterAttached(
        "Line", typeof(string), typeof(IconBinding), new PropertyMetadata(null, (d, e) => Apply(d, e.NewValue is string kind && kind.Length > 0 ? Line(Enum.Parse<LineIconKind>(kind)) : null)));

    public static string? GetName(DependencyObject element) => (string?)element.GetValue(NameProperty);
    public static void SetName(DependencyObject element, string? value) => element.SetValue(NameProperty, value);
    public static string? GetLine(DependencyObject element) => (string?)element.GetValue(LineProperty);
    public static void SetLine(DependencyObject element, string? value) => element.SetValue(LineProperty, value);

    /// <summary>A system glyph icon (Segoe Fluent Icons, falling back to Segoe MDL2 Assets).</summary>
    public static FontIcon Glyph(string name, double? size = null)
    {
        var icon = new FontIcon
        {
            Glyph = IconMap.Glyph(name),
            FontFamily = (FontFamily)Application.Current.Resources["VrfIconFont"],
            FontSize = size ?? (double)Application.Current.Resources["VrfIconSizeCommand"],
        };
        AutomationProperties.SetAccessibilityView(icon, Microsoft.UI.Xaml.Automation.Peers.AccessibilityView.Raw);
        return icon;
    }

    /// <summary>A product line icon; the navigation uses 18, a component card 22, an empty state 40.</summary>
    public static IconElement Line(LineIconKind kind, double? size = null) =>
        LineIcon.Create(kind, size ?? (double)Application.Current.Resources["VrfIconSizeNav"]);

    private static void OnNameChanged(DependencyObject target, DependencyPropertyChangedEventArgs e)
    {
        var name = e.NewValue as string;
        if (target is FontIcon fontIcon)
        {
            // A FontIcon written in XAML (or built in code) takes the glyph and the font from the map as well.
            fontIcon.FontFamily = (FontFamily)Application.Current.Resources["VrfIconFont"];
            fontIcon.Glyph = string.IsNullOrEmpty(name) ? string.Empty : IconMap.Glyph(name);
            return;
        }
        Apply(target, string.IsNullOrEmpty(name) ? null : Glyph(name));
    }

    private static void Apply(DependencyObject target, IconElement? icon)
    {
        switch (target)
        {
            case AppBarButton button: button.Icon = icon; break;
            case AppBarToggleButton toggle: toggle.Icon = icon; break;
            case MenuFlyoutItem item: item.Icon = icon; break;
            case MenuFlyoutSubItem subItem: subItem.Icon = icon; break;
            case NavigationViewItem navItem: navItem.Icon = icon; break;
            default: throw new InvalidOperationException($"{target.GetType().Name} has no Icon to set; use IconBinding.Glyph from code.");
        }
    }
}
