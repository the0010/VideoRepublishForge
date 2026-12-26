using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Windows.System;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// The one place that turns a <see cref="KeyChord"/> into a <see cref="KeyboardAccelerator"/> on a page or the shell. A page declares
/// the shortcuts it uses with <see cref="Bind"/> (the chords themselves live in <see cref="KeyChords"/>), the registry refuses two
/// commands on one chord in the same scope, and the returned handle removes the accelerator again (pages that are cached unbind in Unloaded).
/// A chord without Ctrl / Alt (Delete, Enter, F6 ...) is skipped while a text box has the focus, so typing is never eaten.
/// </summary>
internal static class KeyboardMap
{
    public static readonly KeyBindingRegistry Registry = new();

    public sealed class Handle : IDisposable
    {
        private readonly Action _release;
        private bool _released;
        internal Handle(Action release) => _release = release;
        public void Dispose()
        {
            if (_released) return;
            _released = true;
            _release();
        }
    }

    /// <summary>Binds <paramref name="chord"/> on <paramref name="element"/> (and everything inside it). Returns null when the chord is already taken in the scope.</summary>
    public static Handle? Bind(UIElement element, string scope, string commandId, KeyChord chord, Action invoke)
    {
        if (!Enum.TryParse<VirtualKey>(chord.Key, out var key)) throw new ArgumentException($"Unknown key '{chord.Key}'.", nameof(chord));
        if (!Registry.TryRegister(scope, chord, commandId)) return null;

        var modifiers = VirtualKeyModifiers.None;
        if (chord.Ctrl) modifiers |= VirtualKeyModifiers.Control;
        if (chord.Shift) modifiers |= VirtualKeyModifiers.Shift;
        if (chord.Alt) modifiers |= VirtualKeyModifiers.Menu;
        var accelerator = new KeyboardAccelerator { Key = key, Modifiers = modifiers, IsEnabled = true };
        var plain = !chord.Ctrl && !chord.Alt;
        accelerator.Invoked += (_, args) =>
        {
            if (plain && IsTextInputFocused(element.XamlRoot)) return;
            invoke();
            args.Handled = true;
        };
        // A chord bound on a page or the shell is a page-wide shortcut: with the default (Auto) placement WinUI shows its key as a tool
        // tip ("Ctrl+S") on everything under that element. Controls that deserve a hint set their own tool tip with Hint().
        element.KeyboardAcceleratorPlacementMode = KeyboardAcceleratorPlacementMode.Hidden;
        element.KeyboardAccelerators.Add(accelerator);
        return new Handle(() =>
        {
            element.KeyboardAccelerators.Remove(accelerator);
            Registry.Unregister(scope, chord);
        });
    }

    /// <summary>Text for a tool tip: "Add media (Ctrl+O)".</summary>
    public static string Hint(string label, KeyChord chord) => $"{label}（{chord.Display}）";

    public static bool IsTextInputFocused(XamlRoot? root) =>
        root is not null && FocusManager.GetFocusedElement(root) is TextBox or PasswordBox or RichEditBox or AutoSuggestBox or ComboBox { IsEditable: true };
}
