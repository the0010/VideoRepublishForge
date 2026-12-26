using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// The body of the submit confirmation (kind "submit", also used for a re-confirmed task): the host's <c>facts</c> (account, title, video,
/// category, type, cover, subtitles ...) as a two-column sheet, the warnings in their own block with a glyph, and the one sentence that
/// matters most: a submitted video cannot be taken back by this program. Without <c>facts</c> (an older host) nothing is built here and the
/// dialog keeps its plain text. The default button stays "取消"; the confirm button carries the host's own words (<c>labels.proceed</c>).
/// </summary>
internal static class SubmitConfirmContent
{
    private const string QueuedMarker = "确认后加入投稿队列。";

    public static UIElement? TryBuild(JsonElement result)
    {
        if (result.Str("kind") != "submit") return null;
        var facts = result.Items("facts");
        if (facts.Count == 0) return null;
        var muted = (Style)Application.Current.Resources["VrfMutedTextStyle"];
        var body = (Style)Application.Current.Resources["VrfBodyTextStyle"];
        var stack = new StackPanel { Spacing = 12, MinWidth = 320 };

        var grid = new Grid { ColumnSpacing = 14, RowSpacing = 6 };
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        for (var i = 0; i < facts.Count; i++)
        {
            grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            var label = new TextBlock { Text = facts[i].Str("label"), Style = muted, VerticalAlignment = VerticalAlignment.Top };
            var value = new TextBlock { Text = facts[i].Str("value"), Style = body, TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true };
            Grid.SetRow(label, i); Grid.SetRow(value, i); Grid.SetColumn(value, 1);
            grid.Children.Add(label); grid.Children.Add(value);
        }
        stack.Children.Add(grid);

        var warnings = result.Strings("warnings");
        if (warnings.Count > 0)
        {
            var block = new Grid { ColumnSpacing = 8 };
            block.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            block.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            var glyph = IconBinding.Glyph("StatusNeedsCheck", 16);
            glyph.VerticalAlignment = VerticalAlignment.Top;
            var text = new TextBlock
            {
                Text = string.Join("\n", warnings), TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true,
                Style = (Style)Application.Current.Resources["VrfWarningTextStyle"],
            };
            Grid.SetColumn(text, 1);
            block.Children.Add(glyph); block.Children.Add(text);
            stack.Children.Add(block);
        }

        // what the host adds after its fixed sentence (for example "视频已传到 B 站，将直接重新提交"), then the irreversible part
        var message = result.Str("message");
        var cut = message.IndexOf(QueuedMarker, StringComparison.Ordinal);
        var extra = cut >= 0 ? message[(cut + QueuedMarker.Length)..].Trim() : string.Empty;
        if (extra.Length > 0) stack.Children.Add(new TextBlock { Text = extra, Style = body, TextWrapping = TextWrapping.Wrap });
        stack.Children.Add(new TextBlock { Text = "投稿后不可由本程序撤回；确认后加入投稿队列。", Style = muted, TextWrapping = TextWrapping.Wrap });
        return new ScrollViewer { Content = stack, MaxHeight = 420, VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
    }
}
