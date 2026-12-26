using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// Common page header. <see cref="Description"/> is ONE line (about 60 characters; longer text is trimmed and its full text is the tool
/// tip); anything longer belongs in <see cref="HelpText"/>, which adds a "?" button with a flyout. <see cref="Actions"/> sits at the right
/// edge (below the title under 560 px); <see cref="Selector"/> takes the page's SelectorBar.
/// </summary>
public sealed partial class PageHeader : UserControl
{
    public static readonly DependencyProperty TitleProperty = DependencyProperty.Register(
        nameof(Title), typeof(string), typeof(PageHeader), new PropertyMetadata(string.Empty, (d, _) => ((PageHeader)d).ApplyText()));
    public static readonly DependencyProperty DescriptionProperty = DependencyProperty.Register(
        nameof(Description), typeof(string), typeof(PageHeader), new PropertyMetadata(string.Empty, (d, _) => ((PageHeader)d).ApplyText()));
    public static readonly DependencyProperty HelpTextProperty = DependencyProperty.Register(
        nameof(HelpText), typeof(string), typeof(PageHeader), new PropertyMetadata(string.Empty, (d, _) => ((PageHeader)d).ApplyText()));
    public static readonly DependencyProperty ActionsProperty = DependencyProperty.Register(
        nameof(Actions), typeof(UIElement), typeof(PageHeader), new PropertyMetadata(null, (d, e) => ((PageHeader)d).ActionsHost.Content = e.NewValue));
    public static readonly DependencyProperty SelectorProperty = DependencyProperty.Register(
        nameof(Selector), typeof(UIElement), typeof(PageHeader), new PropertyMetadata(null, (d, e) => ((PageHeader)d).ApplySelector(e.NewValue as UIElement)));

    public PageHeader()
    {
        InitializeComponent();
    }

    public string Title { get => (string)GetValue(TitleProperty); set => SetValue(TitleProperty, value); }
    public string Description { get => (string)GetValue(DescriptionProperty); set => SetValue(DescriptionProperty, value); }
    public string HelpText { get => (string)GetValue(HelpTextProperty); set => SetValue(HelpTextProperty, value); }
    public UIElement? Actions { get => (UIElement?)GetValue(ActionsProperty); set => SetValue(ActionsProperty, value); }
    public UIElement? Selector { get => (UIElement?)GetValue(SelectorProperty); set => SetValue(SelectorProperty, value); }

    private void ApplyText()
    {
        TitleText.Text = Title;
        var description = Description ?? string.Empty;
        DescriptionText.Text = description;
        DescriptionText.Visibility = Visibility.Collapsed;
        ToolTipService.SetToolTip(DescriptionText, description.Length > 0 ? description : null);
        var help = string.Join("\n\n", new[] { description, HelpText ?? string.Empty }.Where(text => !string.IsNullOrWhiteSpace(text)));
        HelpFlyoutText.Text = help;
        HelpButton.Visibility = help.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(this, Title);
    }

    private void ApplySelector(UIElement? selector)
    {
        SelectorHost.Content = selector;
        ArrangeHeader(Root.ActualWidth);
    }

    private void OnRootSizeChanged(object sender, SizeChangedEventArgs e)
    {
        ArrangeHeader(e.NewSize.Width);
    }

    private void ArrangeHeader(double width)
    {
        if (width <= 0) return;
        TitleBlock.Measure(new Windows.Foundation.Size(double.PositiveInfinity, double.PositiveInfinity));
        SelectorHost.Measure(new Windows.Foundation.Size(double.PositiveInfinity, double.PositiveInfinity));
        ActionsHost.Measure(new Windows.Foundation.Size(double.PositiveInfinity, double.PositiveInfinity));
        var selectorBelow = Selector is not null &&
            TitleBlock.DesiredSize.Width + SelectorHost.DesiredSize.Width + ActionsHost.DesiredSize.Width + 24 > width;
        var actionsBelow = LayoutMath.HeaderActionsBelow(width);
        Grid.SetRow(SelectorHost, selectorBelow ? 1 : 0);
        Grid.SetColumn(SelectorHost, selectorBelow ? 0 : 1);
        Grid.SetColumnSpan(SelectorHost, selectorBelow ? 3 : 1);
        SelectorHost.Margin = selectorBelow ? new Thickness(0, 8, 0, 0) : new Thickness(0);
        Grid.SetRow(ActionsHost, actionsBelow ? 2 : 0);
        Grid.SetColumn(ActionsHost, actionsBelow ? 0 : 2);
        Grid.SetColumnSpan(ActionsHost, actionsBelow ? 3 : 1);
        ActionsHost.HorizontalAlignment = actionsBelow ? HorizontalAlignment.Left : HorizontalAlignment.Right;
        ActionsHost.Margin = actionsBelow && Actions is not null ? new Thickness(0, 8, 0, 0) : new Thickness(0);
    }
}
