namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// A keyboard shortcut without any WinUI type. <see cref="Key"/> is the name of a Windows.System.VirtualKey member ("O", "Enter",
/// "F6", "Delete", "Number1"), so the shell maps it back with Enum.Parse.
/// </summary>
public readonly record struct KeyChord(string Key, bool Ctrl = false, bool Shift = false, bool Alt = false)
{
    /// <summary>Text for tool tips and menus, for example "Ctrl+Shift+O".</summary>
    public string Display
    {
        get
        {
            var parts = new List<string>(4);
            if (Ctrl) parts.Add("Ctrl");
            if (Alt) parts.Add("Alt");
            if (Shift) parts.Add("Shift");
            parts.Add(Key.StartsWith("Number", StringComparison.Ordinal) && Key.Length == 7 ? Key[6..] : Key);
            return string.Join("+", parts);
        }
    }

    public override string ToString() => Display;
}

/// <summary>The shortcuts of the product in one place; a page declares which of them it binds (KeyboardMap.Bind).</summary>
public static class KeyChords
{
    public static readonly KeyChord Open = new("O", Ctrl: true);
    public static readonly KeyChord Find = new("F", Ctrl: true);
    public static readonly KeyChord Log = new("L", Ctrl: true);
    public static readonly KeyChord Save = new("S", Ctrl: true);
    public static readonly KeyChord Submit = new("Enter", Ctrl: true);
    public static readonly KeyChord NextRegion = new("F6");
    public static readonly KeyChord Delete = new("Delete");

    /// <summary>Settings page: Ctrl+PageDown / Ctrl+PageUp step to the next / previous settings route (across categories).</summary>
    public static readonly KeyChord NextRoute = new("PageDown", Ctrl: true);
    public static readonly KeyChord PreviousRoute = new("PageUp", Ctrl: true);

    /// <summary>Online page: Ctrl+L puts the cursor in the link box (the same chord opens the log on the speech page; a chord is unique per scope).</summary>
    public static readonly KeyChord FocusLink = new("L", Ctrl: true);

    // Row operations of a table (the translation page's subtitle rows).
    public static readonly KeyChord MergeRows = new("M", Ctrl: true);
    public static readonly KeyChord Retranslate = new("T", Ctrl: true);
    public static readonly KeyChord EditRow = new("F2");
    public static readonly KeyChord OpenRow = new("Enter");
    public static readonly KeyChord GoToRow = new("G", Ctrl: true);

    /// <summary>Ctrl+1 … Ctrl+6 jump to the navigation items (bound by the shell).</summary>
    public static KeyChord Page(int number)
    {
        if (number is < 1 or > 9) throw new ArgumentOutOfRangeException(nameof(number));
        return new KeyChord("Number" + number, Ctrl: true);
    }
}

/// <summary>Tracks which chord a scope already uses, so two commands cannot silently share one shortcut.</summary>
public sealed class KeyBindingRegistry
{
    private readonly Dictionary<(string Scope, KeyChord Chord), string> _bound = new();

    /// <summary>Registers <paramref name="commandId"/> for the chord in the scope. Returns false when another command already has it.</summary>
    public bool TryRegister(string scope, KeyChord chord, string commandId)
    {
        var key = (scope, chord);
        if (_bound.TryGetValue(key, out var existing) && existing != commandId) return false;
        _bound[key] = commandId;
        return true;
    }

    public bool Unregister(string scope, KeyChord chord) => _bound.Remove((scope, chord));

    public string? CommandFor(string scope, KeyChord chord) => _bound.TryGetValue((scope, chord), out var id) ? id : null;

    public IReadOnlyList<(KeyChord Chord, string CommandId)> Bindings(string scope) =>
        _bound.Where(pair => pair.Key.Scope == scope).Select(pair => (pair.Key.Chord, pair.Value)).ToList();
}
