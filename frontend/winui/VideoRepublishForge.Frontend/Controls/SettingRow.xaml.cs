using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>Title + explanation on the left, <see cref="Field"/> on the right; stacks under 560 px. A page puts rows into a card and separates them with a 1 px line.</summary>
public sealed partial class SettingRow : UserControl
{
    public static readonly DependencyProperty TitleProperty = DependencyProperty.Register(
        nameof(Title), typeof(string), typeof(SettingRow), new PropertyMetadata(string.Empty, (d, _) => ((SettingRow)d).ApplyText()));
    public static readonly DependencyProperty DescriptionProperty = DependencyProperty.Register(
        nameof(Description), typeof(string), typeof(SettingRow), new PropertyMetadata(string.Empty, (d, _) => ((SettingRow)d).ApplyText()));
    public static readonly DependencyProperty IconNameProperty = DependencyProperty.Register(
        nameof(IconName), typeof(string), typeof(SettingRow), new PropertyMetadata(string.Empty, (d, _) => ((SettingRow)d).ApplyText()));
    public static readonly DependencyProperty FieldProperty = DependencyProperty.Register(
        nameof(Field), typeof(UIElement), typeof(SettingRow), new PropertyMetadata(null, (d, e) => ((SettingRow)d).FieldHost.Content = e.NewValue));

    private bool _stacked;
    private bool _forceStacked;

    public SettingRow()
    {
        InitializeComponent();
    }

    public string Title { get => (string)GetValue(TitleProperty); set => SetValue(TitleProperty, value); }
    public string Description { get => (string)GetValue(DescriptionProperty); set => SetValue(DescriptionProperty, value); }

    /// <summary>Optional icon (an <see cref="IconMap"/> name); the plan puts icons on categories, not on rows, so this is empty by default.</summary>
    public string IconName { get => (string)GetValue(IconNameProperty); set => SetValue(IconNameProperty, value); }

    /// <summary>The control that edits the setting.</summary>
    public UIElement? Field { get => (UIElement?)GetValue(FieldProperty); set => SetValue(FieldProperty, value); }

    /// <summary>True when the control always sits under the text (a wide editor: lists, composite editors).</summary>
    public bool ForceStacked { get => _forceStacked; set { _forceStacked = value; OnRootSizeChanged(this, null); } }

    /// <summary>True while the control sits under the text.</summary>
    public bool IsStacked => _stacked;

    private void ApplyText()
    {
        TitleText.Text = Title;
        HelpText.Text = Description;
        HelpText.Visibility = string.IsNullOrEmpty(Description) ? Visibility.Collapsed : Visibility.Visible;
        IconBinding.SetName(GlyphIcon, string.IsNullOrEmpty(IconName) ? null : IconName);
        GlyphIcon.Visibility = string.IsNullOrEmpty(IconName) ? Visibility.Collapsed : Visibility.Visible;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(FieldHost, Title);
    }

    private void OnRootSizeChanged(object sender, SizeChangedEventArgs? e)
    {
        var stacked = _forceStacked || (e is not null && LayoutMath.SettingRowStacked(e.NewSize.Width));
        if (e is null && !_forceStacked && _stacked == false) return;
        if (stacked == _stacked) return;
        _stacked = stacked;
        if (stacked)
        {
            Grid.SetRow(FieldHost, 1);
            Grid.SetColumn(FieldHost, 1);
            Grid.SetColumnSpan(FieldHost, 2);
            FieldHost.HorizontalAlignment = HorizontalAlignment.Stretch;
            FieldHost.MaxWidth = double.PositiveInfinity;
            FieldHost.Margin = new Thickness(0);
        }
        else
        {
            Grid.SetRow(FieldHost, 0);
            Grid.SetColumn(FieldHost, 2);
            Grid.SetColumnSpan(FieldHost, 1);
            FieldHost.HorizontalAlignment = HorizontalAlignment.Right;
            FieldHost.MaxWidth = 320;
            FieldHost.Margin = new Thickness(16, 0, 0, 0);
        }
    }
}
