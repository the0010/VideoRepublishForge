using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Representative settings cards on synthetic, in-memory state. Nothing here reads or writes
/// the real configuration (QSettings, ui_settings.json, api_config.json, local_data).
/// </summary>
public sealed partial class SettingsPage : Page
{
    private readonly bool _ready;

    public SettingsPage()
    {
        InitializeComponent();

        ThemeBox.SelectedIndex = PrototypeSettings.Theme switch
        {
            ElementTheme.Light => 1,
            ElementTheme.Dark => 2,
            _ => 0,
        };
        ReduceMotionSwitch.IsOn = PrototypeSettings.ReduceMotion;
        OpacitySlider.Value = PrototypeSettings.SurfaceOpacityPercent;
        UpdateOpacityMapping();
        RefreshWindowInfo();

        _ready = true;
    }

    private void OnThemeChanged(object sender, SelectionChangedEventArgs e)
    {
        if (!_ready || ThemeBox.SelectedItem is not ComboBoxItem item)
        {
            return;
        }

        var theme = (item.Tag as string) switch
        {
            "Light" => ElementTheme.Light,
            "Dark" => ElementTheme.Dark,
            _ => ElementTheme.Default,
        };
        App.MainWindow?.ApplyTheme(theme);
    }

    private void OnReduceMotionToggled(object sender, RoutedEventArgs e)
    {
        if (_ready)
        {
            PrototypeSettings.ReduceMotion = ReduceMotionSwitch.IsOn;
        }
    }

    private void OnOpacityChanged(object sender, Microsoft.UI.Xaml.Controls.Primitives.RangeBaseValueChangedEventArgs e)
    {
        if (!_ready)
        {
            return;
        }

        PrototypeSettings.SurfaceOpacityPercent = (int)Math.Round(OpacitySlider.Value);
        UpdateOpacityMapping();
    }

    // Plan 5.2: record "saved value -> actual effect" instead of silently dropping unsupported values.
    private void UpdateOpacityMapping()
    {
        OpacityMappingText.Text =
            $"保存值 {PrototypeSettings.SurfaceOpacityPercent}% → 实际效果：P1 未应用（标准纯色窗口，无图片/Acrylic），保存值原样保留。";
    }

    private void OnResizeSmall(object sender, RoutedEventArgs e) => ResizeAndRefresh(800, 620);

    private void OnResizeLarge(object sender, RoutedEventArgs e) => ResizeAndRefresh(1200, 850);

    private void OnRefreshInfo(object sender, RoutedEventArgs e) => RefreshWindowInfo();

    private void ResizeAndRefresh(double width, double height)
    {
        App.MainWindow?.ResizeClient(width, height);
        RefreshWindowInfo();
    }

    private void RefreshWindowInfo()
    {
        WindowInfoText.Text = App.MainWindow?.DescribeWindow() ?? "窗口尚未创建";
    }
}
