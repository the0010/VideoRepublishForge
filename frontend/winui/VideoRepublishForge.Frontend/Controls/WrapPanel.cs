using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using Windows.Foundation;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// Lays its children out in a line and starts a new line when the next child does not fit (no third-party package; the line breaking
/// itself is <see cref="WrapLayout"/>). PageKit.Row returns it, so a row of buttons never sticks out of a narrow window (800 x 620).
/// Collapsed children take no space and no spacing. A child wider than the line is measured with the line width, so wrapping text
/// shrinks instead of overflowing.
/// </summary>
public sealed class WrapPanel : Panel
{
    public static readonly DependencyProperty OrientationProperty = DependencyProperty.Register(
        nameof(Orientation), typeof(Orientation), typeof(WrapPanel), new PropertyMetadata(Orientation.Horizontal, OnLayoutPropertyChanged));
    public static readonly DependencyProperty HorizontalSpacingProperty = DependencyProperty.Register(
        nameof(HorizontalSpacing), typeof(double), typeof(WrapPanel), new PropertyMetadata(0.0, OnLayoutPropertyChanged));
    public static readonly DependencyProperty VerticalSpacingProperty = DependencyProperty.Register(
        nameof(VerticalSpacing), typeof(double), typeof(WrapPanel), new PropertyMetadata(0.0, OnLayoutPropertyChanged));

    public Orientation Orientation { get => (Orientation)GetValue(OrientationProperty); set => SetValue(OrientationProperty, value); }
    public double HorizontalSpacing { get => (double)GetValue(HorizontalSpacingProperty); set => SetValue(HorizontalSpacingProperty, value); }
    public double VerticalSpacing { get => (double)GetValue(VerticalSpacingProperty); set => SetValue(VerticalSpacingProperty, value); }

    private static void OnLayoutPropertyChanged(DependencyObject d, DependencyPropertyChangedEventArgs e)
    {
        if (d is WrapPanel panel) { panel.InvalidateMeasure(); }
    }

    private bool Horizontal => Orientation == Orientation.Horizontal;
    private double MainSpacing => Horizontal ? HorizontalSpacing : VerticalSpacing;
    private double CrossSpacing => Horizontal ? VerticalSpacing : HorizontalSpacing;

    private List<UIElement> Participants() => Children.Where(child => child.Visibility != Visibility.Collapsed).ToList();

    protected override Size MeasureOverride(Size availableSize)
    {
        var children = Participants();
        var availableMain = Horizontal ? availableSize.Width : availableSize.Height;
        var childLimit = Horizontal ? new Size(availableSize.Width, double.PositiveInfinity) : new Size(double.PositiveInfinity, availableSize.Height);
        var sizes = new List<(double Main, double Cross)>(children.Count);
        foreach (var child in children)
        {
            child.Measure(childLimit);
            var desired = child.DesiredSize;
            sizes.Add(Horizontal ? (desired.Width, desired.Height) : (desired.Height, desired.Width));
        }
        var result = WrapLayout.Arrange(sizes, availableMain, MainSpacing, CrossSpacing);
        return Horizontal ? new Size(result.MainExtent, result.CrossExtent) : new Size(result.CrossExtent, result.MainExtent);
    }

    protected override Size ArrangeOverride(Size finalSize)
    {
        var children = Participants();
        var sizes = children.Select(child => Horizontal ? (child.DesiredSize.Width, child.DesiredSize.Height) : (child.DesiredSize.Height, child.DesiredSize.Width)).ToList();
        var result = WrapLayout.Arrange(sizes, Horizontal ? finalSize.Width : finalSize.Height, MainSpacing, CrossSpacing);
        foreach (var placement in result.Placements)
        {
            var child = children[placement.Index];
            var desired = child.DesiredSize;
            // The slot spans the whole line, so the child's own alignment (Stretch, Bottom, Center) works as it does in a StackPanel.
            var rect = Horizontal
                ? new Rect(placement.Main, placement.Cross, Math.Min(desired.Width, finalSize.Width), placement.LineCross)
                : new Rect(placement.Cross, placement.Main, placement.LineCross, Math.Min(desired.Height, finalSize.Height));
            child.Arrange(rect);
        }
        return finalSize;
    }
}
