using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// A state in words, a glyph and a colour. Set <see cref="Kind"/> (usually from <see cref="StateMap"/>) and <see cref="Text"/>; an
/// empty text shows the kind's default word. The accessibility name is "状态：…", same as the Qt badge.
/// </summary>
public sealed partial class StatusBadge : UserControl
{
    public static readonly DependencyProperty KindProperty = DependencyProperty.Register(
        nameof(Kind), typeof(BadgeKind), typeof(StatusBadge), new PropertyMetadata(BadgeKind.Neutral, (d, _) => ((StatusBadge)d).Apply()));
    public static readonly DependencyProperty TextProperty = DependencyProperty.Register(
        nameof(Text), typeof(string), typeof(StatusBadge), new PropertyMetadata(string.Empty, (d, _) => ((StatusBadge)d).Apply()));

    public StatusBadge()
    {
        InitializeComponent();
        Loaded += (_, _) => Apply();
        Apply();
    }

    public BadgeKind Kind { get => (BadgeKind)GetValue(KindProperty); set => SetValue(KindProperty, value); }
    public string Text { get => (string)GetValue(TextProperty); set => SetValue(TextProperty, value); }

    private void Apply()
    {
        var kind = Kind;
        var text = string.IsNullOrEmpty(Text) ? StateMap.DefaultText(kind) : Text;
        GlyphIcon.Glyph = StateMap.Glyph(kind);
        LabelText.Text = text;
        AutomationProperties.SetName(this, StateMap.AutomationName(text));
        VisualStateManager.GoToState(this, kind.ToString(), false);
    }
}
