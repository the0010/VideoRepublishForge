using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Automation.Peers;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Clicking a blank part of the window takes the keyboard focus out of a text box (as in Qt and the browser), so the caret and the
/// clear button go away and the box commits its value on LostFocus. WinUI keeps the focus where it was when the press lands on
/// something that does not take the focus itself; once the press has been handled and the same text input still has the focus,
/// it is handed to an invisible sink. Presses inside that text input, on a button, a scroll bar or selectable text are left alone.
/// </summary>
internal static class FocusRelease
{
    public static void Attach(Panel root)
    {
        // A panel without a background is not hit-testable, so a press on an empty stretch would reach nothing.
        root.Background ??= new SolidColorBrush(Microsoft.UI.Colors.Transparent);
        var sink = new ContentControl
        {
            Width = 1, Height = 1, Opacity = 0, IsTabStop = false, UseSystemFocusVisuals = false, IsHitTestVisible = false,
            HorizontalAlignment = HorizontalAlignment.Left, VerticalAlignment = VerticalAlignment.Top,
        };
        AutomationProperties.SetAccessibilityView(sink, AccessibilityView.Raw);
        // The sink is a tab stop only while it holds the focus, so it never shows up in the Tab order otherwise.
        sink.LostFocus += (_, _) => sink.IsTabStop = false;
        root.Children.Insert(0, sink);

        root.AddHandler(UIElement.PointerPressedEvent, new PointerEventHandler((_, args) =>
        {
            if (!KeyboardMap.IsTextInputFocused(root.XamlRoot)) return;
            var focused = FocusManager.GetFocusedElement(root.XamlRoot);
            if (KeepsFocus(args.OriginalSource as DependencyObject, focused)) return;
            // Controls that take the focus on a press (another text box, a list item, a combo box) have done so by now or do it
            // while the press is still being routed; only a focus that is still on the same text input afterwards is released.
            root.DispatcherQueue.TryEnqueue(() =>
            {
                if (root.XamlRoot is null || !ReferenceEquals(FocusManager.GetFocusedElement(root.XamlRoot), focused)) return;
                sink.IsTabStop = true;
                if (!sink.Focus(FocusState.Programmatic)) sink.IsTabStop = false;
            });
        }), handledEventsToo: true);
    }

    /// <summary>True when the press is inside the focused element, on a button (which may keep the focus on purpose), a scroll bar or selectable text.</summary>
    private static bool KeepsFocus(DependencyObject? source, object? focused)
    {
        for (var node = source; node is not null; node = VisualTreeHelper.GetParent(node))
        {
            if (ReferenceEquals(node, focused)) return true;
            switch (node)
            {
                case ButtonBase or ScrollBar or Thumb:
                case TextBlock { IsTextSelectionEnabled: true }:
                case RichTextBlock { IsTextSelectionEnabled: true }:
                    return true;
            }
        }
        return false;
    }
}
