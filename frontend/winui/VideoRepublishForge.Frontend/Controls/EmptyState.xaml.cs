using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// "Nothing here yet" with a next step: an icon (<see cref="LineKind"/>, a product line icon, or else <see cref="IconName"/>, a system glyph from
/// <see cref="IconMap"/>), <see cref="Message"/>, an optional second line (<see cref="Hint"/>) and a
/// primary button (<see cref="ActionText"/> + <see cref="ActionClick"/>). <see cref="IsDropHighlighted"/> frames it while a drag is over it.
/// </summary>
public sealed partial class EmptyState : UserControl
{
    public static readonly DependencyProperty IconNameProperty = DependencyProperty.Register(
        nameof(IconName), typeof(string), typeof(EmptyState), new PropertyMetadata("Folder", (d, _) => ((EmptyState)d).Apply()));
    public static readonly DependencyProperty LineKindProperty = DependencyProperty.Register(
        nameof(LineKind), typeof(string), typeof(EmptyState), new PropertyMetadata(string.Empty, (d, _) => ((EmptyState)d).Apply()));
    public static readonly DependencyProperty MessageProperty = DependencyProperty.Register(
        nameof(Message), typeof(string), typeof(EmptyState), new PropertyMetadata(string.Empty, (d, _) => ((EmptyState)d).Apply()));
    public static readonly DependencyProperty HintProperty = DependencyProperty.Register(
        nameof(Hint), typeof(string), typeof(EmptyState), new PropertyMetadata(string.Empty, (d, _) => ((EmptyState)d).Apply()));
    public static readonly DependencyProperty ActionTextProperty = DependencyProperty.Register(
        nameof(ActionText), typeof(string), typeof(EmptyState), new PropertyMetadata(string.Empty, (d, _) => ((EmptyState)d).Apply()));
    public static readonly DependencyProperty IsDropHighlightedProperty = DependencyProperty.Register(
        nameof(IsDropHighlighted), typeof(bool), typeof(EmptyState), new PropertyMetadata(false, (d, _) => ((EmptyState)d).Apply()));

    public EmptyState()
    {
        InitializeComponent();
        Apply();
    }

    public event RoutedEventHandler? ActionClick;

    /// <summary>The system glyph (an <see cref="IconMap"/> name) shown above the message when <see cref="LineKind"/> is not set.</summary>
    public string IconName { get => (string)GetValue(IconNameProperty); set => SetValue(IconNameProperty, value); }
    /// <summary>A product line icon (a <see cref="LineIconKind"/> name, e.g. "Film") shown above the message; it wins over <see cref="IconName"/>.</summary>
    public string LineKind { get => (string)GetValue(LineKindProperty); set => SetValue(LineKindProperty, value); }
    public string Message { get => (string)GetValue(MessageProperty); set => SetValue(MessageProperty, value); }
    public string Hint { get => (string)GetValue(HintProperty); set => SetValue(HintProperty, value); }
    public string ActionText { get => (string)GetValue(ActionTextProperty); set => SetValue(ActionTextProperty, value); }
    public bool IsDropHighlighted { get => (bool)GetValue(IsDropHighlightedProperty); set => SetValue(IsDropHighlightedProperty, value); }

    private void Apply()
    {
        IconHost.Content = Enum.TryParse<LineIconKind>(LineKind, out var kind)
            ? LineIcon.Create(kind, 40)
            : IconBinding.Glyph(string.IsNullOrEmpty(IconName) ? "Folder" : IconName, 40);
        MessageText.Text = Message;
        HintText.Text = Hint;
        HintText.Visibility = string.IsNullOrEmpty(Hint) ? Visibility.Collapsed : Visibility.Visible;
        ActionButton.Content = ActionText;
        ActionButton.Visibility = string.IsNullOrEmpty(ActionText) ? Visibility.Collapsed : Visibility.Visible;
        VisualStateManager.GoToState(this, IsDropHighlighted ? "DropHighlighted" : "Normal", false);
    }

    private void OnActionClick(object sender, RoutedEventArgs e) => ActionClick?.Invoke(this, e);
}
