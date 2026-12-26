using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Input;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>What a field does after an automatic write of the settings (see <c>ProductSettingsPage.AutoSave.cs</c>): the controls stay usable while the host answers.</summary>
internal static class AutoWrite
{
    public static bool SameValue(object? left, object? right) =>
        left is IEnumerable<string> a && right is IEnumerable<string> b ? a.SequenceEqual(b) : Equals(left, right);

    public static bool IsFocusedWithin(FrameworkElement editor)
    {
        if (editor.XamlRoot is null || FocusManager.GetFocusedElement(editor.XamlRoot) is not DependencyObject focused) return false;
        for (DependencyObject? node = focused; node is not null; node = Microsoft.UI.Xaml.Media.VisualTreeHelper.GetParent(node))
            if (ReferenceEquals(node, editor)) return true;
        return false;
    }

    /// <summary>
    /// After a write: a field the user did not touch since shows what the host saved (the host may have normalized it); a field the user changed again, or one that
    /// is being typed into, keeps what is in its box and is only measured against the new saved value from now on. Call it while the page ignores edits.
    /// Returns true when the user changed the field again since it was sent (another write is due); a box that merely shows the text before the host normalized it
    /// does not count, otherwise the same write would repeat for as long as the box has the focus.
    /// </summary>
    public static bool After(SettingField field, IDictionary<string, object?> sent, JsonElement actual)
    {
        bool touchedAgain;
        if (sent.TryGetValue(field.Key, out var written))
        {
            field.TryCollect(out var now);
            touchedAgain = !SameValue(now, written);
        }
        else touchedAgain = field.Changed;
        if (touchedAgain || (field.Typed && IsFocusedWithin(field.Editor))) field.Rebase(actual);
        else field.Load(actual);
        return touchedAgain;
    }
}
