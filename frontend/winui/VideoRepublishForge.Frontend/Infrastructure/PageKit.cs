using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Small builders shared by the code-built host pages (submission, terms, components). They only create
/// controls with the shared design tokens; they hold no state and no host authority.
/// </summary>
internal static class PageKit
{
    private static Style S(string key) => (Style)Application.Current.Resources[key];

    public static TextBlock Title(string text) => new() { Text = text, Style = S("VrfPageTitleStyle") };
    public static TextBlock Section(string text) => new() { Text = text, Style = S("VrfSectionTitleStyle") };
    public static TextBlock Body(string text = "") => new() { Text = text, Style = S("VrfBodyTextStyle"), TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true };
    public static TextBlock Muted(string text = "") => new() { Text = text, Style = S("VrfMutedTextStyle"), TextWrapping = TextWrapping.Wrap };

    public static Border Card(params UIElement[] children)
    {
        var panel = new StackPanel { Spacing = 10 };
        foreach (var child in children) panel.Children.Add(child);
        return new Border { Style = S("VrfCardStyle"), Child = panel };
    }

    public static Button Btn(string text, RoutedEventHandler click, bool accent = false, string? icon = null)
    {
        var button = new Button { Content = icon is null ? text : IconText(icon, text) };
        if (icon is not null) Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(button, text);
        if (accent) button.Style = S("VrfAccentButtonStyle");
        button.Click += click;
        return button;
    }

    /// <summary>A button face with an <see cref="IconMap"/> icon in front of the text (at most one icon per button; the text stays the name).</summary>
    public static StackPanel IconText(string iconName, string text)
    {
        var face = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 6 };
        face.Children.Add(IconBinding.Glyph(iconName, 14));
        face.Children.Add(new TextBlock { Text = text });
        return face;
    }

    /// <summary>
    /// A destructive action (delete, discard): outlined and tinted, with a trash glyph and a verb. The dark danger colour equals the
    /// default accent, so colour never carries the meaning alone; the caller still asks for confirmation.
    /// </summary>
    public static Button Danger(string text, RoutedEventHandler click, string iconName = "Delete")
    {
        var content = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 6 };
        content.Children.Add(IconBinding.Glyph(iconName, 14));
        content.Children.Add(new TextBlock { Text = text });
        var button = new Button { Content = content, Style = S("VrfDangerButtonStyle") };
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(button, text);
        button.Click += click;
        return button;
    }

    /// <summary>A low-emphasis button for toolbars and row actions (no fill until hovered).</summary>
    public static Button Subtle(string text, RoutedEventHandler click)
    {
        var button = new Button { Content = text, Style = S("VrfSubtleButtonStyle") };
        button.Click += click;
        return button;
    }

    /// <summary>The common page header (title, one line of description, optional help text, actions and sub-navigation).</summary>
    public static PageHeader Header(string title, string description = "", string help = "", UIElement? actions = null, UIElement? selector = null) =>
        new() { Title = title, Description = description, HelpText = help, Actions = actions, Selector = selector };

    public static StatusBadge Badge(BadgeKind kind, string text = "") => new() { Kind = kind, Text = text };

    /// <summary>A setting row (title and explanation left, control right).</summary>
    public static SettingRow SettingRow(string title, UIElement field, string description = "") =>
        new() { Title = title, Description = description, Field = field };

    /// <summary>A 1 px rule, for example between the setting rows of one card.</summary>
    public static Border Divider() => new() { Style = S("VrfDividerStyle") };

    /// <summary>
    /// A wrapping row: children sit side by side and move to the next line when the width is short (it replaced the horizontal
    /// StackPanel, which clipped at 800 x 620). Alignment of each child works inside its line, as it did in the StackPanel.
    /// </summary>
    public static WrapPanel Row(params UIElement[] children)
    {
        var panel = new WrapPanel { HorizontalSpacing = 8, VerticalSpacing = 8 };
        foreach (var child in children) panel.Children.Add(child);
        return panel;
    }

    public static TextBox Text(string header, bool multiline = false, string? placeholder = null)
    {
        var box = new TextBox { Header = header, PlaceholderText = placeholder ?? string.Empty };
        if (multiline)
        {
            box.AcceptsReturn = true;
            box.TextWrapping = TextWrapping.Wrap;
            box.MinHeight = 90;
            box.MaxHeight = 220;
        }
        return box;
    }

    public static InfoBar Notice() => new() { IsOpen = false, IsClosable = true, Severity = InfoBarSeverity.Informational };

    public static void Show(InfoBar bar, string message, InfoBarSeverity severity)
    {
        bar.Severity = severity;
        bar.Message = message;
        bar.IsOpen = message.Length > 0;
    }

    public static bool Connected => App.Bridge?.IsConnected == true;

    /// <summary>
    /// A short result for the user in the shell's notice stack (it does not move the page). The same <paramref name="id"/> replaces the
    /// earlier notice of that id, so a page can keep one "latest result" line without piling messages up.
    /// </summary>
    public static void Notify(string id, string message, InfoBarSeverity severity, string? actionText = null, Action? action = null) =>
        App.MainWindow?.Notifier.Post(id, severity switch
        {
            InfoBarSeverity.Success => NoticeSeverity.Success,
            InfoBarSeverity.Warning => NoticeSeverity.Warning,
            InfoBarSeverity.Error => NoticeSeverity.Error,
            _ => NoticeSeverity.Info,
        }, message, null, actionText, action);

    /// <summary>The message names the component page as the next step: the notice carries a button that opens it.</summary>
    public static void NotifyWithComponents(string id, string message, InfoBarSeverity severity) =>
        Notify(id, message, severity, message.Contains("“组件”页") ? "前往组件页" : null,
            message.Contains("“组件”页") ? () => App.MainWindow?.NavigateTo("components") : null);

    /// <summary>Runs a host operation, reporting a failure on <paramref name="bar"/> instead of throwing.</summary>
    public static async Task<bool> TryAsync(InfoBar bar, Func<Task> operation, string failure = "操作未完成")
    {
        try { await operation(); return true; }
        catch (Exception ex)
        {
            Show(bar, $"{failure}：{HostUi.Describe(ex)}", InfoBarSeverity.Error);
            return false;
        }
    }

    public static async Task<bool> ConfirmAsync(XamlRoot root, string title, string content, string primary)
    {
        var dialog = HostUi.CreateDialog(root, title, new TextBlock { Text = content, TextWrapping = TextWrapping.Wrap }, primary: primary, close: "返回");
        return await dialog.ShowAsync() == ContentDialogResult.Primary;
    }

    /// <summary>
    /// Runs an interrupting command (stop, cancel) WITHOUT the page's busy gate: the page's normal run helper ignores a
    /// click while an earlier request is still in flight, which would swallow the very click that has to win
    /// (docs/ui-design-guide.md: "stop comes before everything else"). Nothing is shown or enabled here: the caller sets
    /// its own local "stopping" state before calling and rolls it back in <paramref name="onFailure"/>, which receives the
    /// user-facing reason. Returns whether the command completed; it never throws.
    /// </summary>
    public static async Task<bool> RunImmediate(Func<Task> command, Action<string> onFailure, string failure = "操作未完成")
    {
        try { await command(); return true; }
        catch (Exception ex)
        {
            onFailure($"{failure}：{HostUi.Describe(ex)}");
            return false;
        }
    }

    public static string FormatBytes(long bytes) =>
        bytes >= 1L << 30 ? $"{bytes / (double)(1L << 30):0.0} GB" : bytes >= 1L << 20 ? $"{bytes / (double)(1L << 20):0.0} MB" : $"{bytes / 1024.0:0} KB";
}
