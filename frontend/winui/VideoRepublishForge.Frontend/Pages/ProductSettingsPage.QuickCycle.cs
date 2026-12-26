using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Pages;

public sealed partial class ProductSettingsPage
{
    private FrameworkElement _quickCycleSection = null!;

    private void CreateQuickCycleFields()
    {
        StackPanel Choices(string group, params CycleField[] fields)
        {
            var row = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 4 };
            foreach (var field in fields)
            {
                Set(field);
                AutomationProperties.SetName(field.Button, $"{group}，{field.Label}");
                row.Children.Add(field.Editor);
            }
            return row;
        }

        var themes = Choices("主题",
            new CycleField("winui_quick_theme_dark", "深色", "QuietHours"),
            new CycleField("winui_quick_theme_light", "浅色", "Brightness"),
            new CycleField("winui_quick_theme_auto", "跟随系统", "Monitor"));
        var materials = Choices("窗口材质",
            new CycleField("winui_quick_mode_image", "图片背景", "Photo"),
            new CycleField("winui_quick_mode_mica", "Mica", null),
            new CycleField("winui_quick_mode_acrylic", "Acrylic", null));

        _quickCycleSection = SettingLayout.FormSection("左下角主题按钮", new[]
        {
            SettingLayout.FormRow("主题", "可多选。全部取消时默认轮换深色和浅色。", themes),
            SettingLayout.FormRow("窗口材质", "每个主题依次切换所选材质。不选则保持当前材质。图片背景需先选图。", materials),
        });
        _quickCycleSection.Visibility = Visibility.Collapsed;
    }

    private sealed class CycleField : SettingField
    {
        public ToggleButton Button { get; } = new()
        {
            Width = 24, Height = 24, MinWidth = 0, MinHeight = 0,
            Padding = new Thickness(0), CornerRadius = new CornerRadius(12),
            HorizontalAlignment = HorizontalAlignment.Center,
            VerticalAlignment = VerticalAlignment.Center,
        };
        public override FrameworkElement Editor { get; }
        protected override object Current => Button.IsChecked == true;
        public override void SetEnabled(bool enabled) => Button.IsEnabled = enabled;
        public override void Rebase(JsonElement values) => Loaded = values.Bool(Key);
        public override void Load(JsonElement values)
        {
            var value = values.Bool(Key);
            Loaded = value;
            Button.IsChecked = value;
        }

        public CycleField(string key, string label, string? icon) : base(key, label)
        {
            Button.Content = icon is null ? new TextBlock { Text = label[..1], FontSize = 13 } : IconBinding.Glyph(icon, 14);
            ToolTipService.SetToolTip(Button, $"切换时包含{label}");
            var ring = new Border
            {
                Width = 32, Height = 32, CornerRadius = new CornerRadius(16),
                Style = (Style)Application.Current.Resources["VrfCycleRingStyle"],
                Child = Button,
            };
            var caption = new TextBlock { Text = label, FontSize = 12, HorizontalAlignment = HorizontalAlignment.Center };
            var item = new StackPanel { MinWidth = 60, Spacing = 2 };
            item.Children.Add(ring);
            item.Children.Add(caption);
            Editor = item;
            item.Tapped += (_, e) =>
            {
                if (Button.IsEnabled) Button.IsChecked = Button.IsChecked != true;
                e.Handled = true;
            };
            Button.Tapped += (_, e) => e.Handled = true;
            Button.Checked += (_, _) => ChangedSelection(true);
            Button.Unchecked += (_, _) => ChangedSelection(false);

            void ChangedSelection(bool selected)
            {
                ring.BorderThickness = new Thickness(selected ? 2 : 0);
                RaiseEdited();
            }
        }
    }
}
