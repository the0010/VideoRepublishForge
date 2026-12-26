namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// The 16 outlines of the Qt <c>gui/line_icons.py</c> (24 x 24 grid, stroke 1.65). Their path data are the <c>VrfLine&lt;Kind&gt;Data</c> strings in
/// Themes/Icons.xaml; <c>Controls/LineIcon</c> draws them.
/// </summary>
public enum LineIconKind
{
    Download, Film, Code, Link, Microphone, Chip, Wave, Book, Package, Folder, Info, Reload, Close, Edit, Send, Settings,
}

/// <summary>
/// The only place that knows an icon code point. Pages and controls ask for a NAME (<c>IconMap.Glyph("Save")</c>, or the attached
/// <c>IconBinding.Name="Save"</c> in XAML); they never write a <c>Symbol</c> or a raw code point. The glyphs are Segoe Fluent Icons with Segoe MDL2 Assets
/// as the fallback (Windows 10). All code points are in the font's private use range E700 - F8FF, and every one of them was checked against the
/// installed SegoeIcons.ttf and segmdl2.ttf (see docs/winui-ui-parity-20261030/A-appearance-icons.md section 6). No WinUI type here: the tests project links this file.
/// </summary>
public static class IconMap
{
    /// <summary>The font family list for a glyph: Fluent first, MDL2 as the fallback.</summary>
    public const string FontFamilyName = "Segoe Fluent Icons, Segoe MDL2 Assets";

    public const int FirstCodePoint = 0xE700;
    public const int LastCodePoint = 0xF8FF;

    private static readonly Dictionary<string, int> CodePoints = new(StringComparer.Ordinal)
    {
        // Commands (one icon, one meaning: docs/winui-ui-parity-20261030/A-appearance-icons.md section 6.6).
        ["Add"] = 0xE710,
        ["OpenFolder"] = 0xE838,
        ["Folder"] = 0xE8B7,
        ["OpenFile"] = 0xE8E5,
        ["Import"] = 0xE8B5,
        ["Export"] = 0xEDE1,
        ["Save"] = 0xE74E,
        ["Delete"] = 0xE74D,
        ["Remove"] = 0xE738,
        ["Clear"] = 0xE894,
        ["Cancel"] = 0xE711,
        ["Play"] = 0xE768,
        ["Pause"] = 0xE769,
        ["Stop"] = 0xE71A,
        ["Sync"] = 0xE895,
        ["Refresh"] = 0xE72C,
        ["Undo"] = 0xE7A7,
        ["Redo"] = 0xE7A6,
        ["Copy"] = 0xE8C8,
        ["Link"] = 0xE71B,
        ["Search"] = 0xE721,
        ["Paste"] = 0xE77F,
        ["CheckMark"] = 0xE73E,
        ["Diagnostic"] = 0xE9D9,
        ["Info"] = 0xE946,
        ["Help"] = 0xE897,
        ["Settings"] = 0xE713,
        ["Download"] = 0xE896,
        ["Upload"] = 0xE898,
        ["Send"] = 0xE724,
        ["Microphone"] = 0xE720,
        ["Video"] = 0xE714,
        ["Movies"] = 0xE8B2,
        ["Pin"] = 0xE718,
        ["Photo"] = 0xE91B,
        ["Tag"] = 0xE8EC,
        ["Globe"] = 0xE774,
        ["Cloud"] = 0xE753,
        ["Document"] = 0xE8A5,
        ["Library"] = 0xE8F1,
        ["Dictionary"] = 0xE82D,
        ["Repair"] = 0xE90F,
        ["ZipFolder"] = 0xF012,
        ["BulletedList"] = 0xE8FD,
        ["Edit"] = 0xE70F,
        ["More"] = 0xE712,
        ["Filter"] = 0xE71C,
        ["View"] = 0xE890,
        ["GoTo"] = 0xE751,
        ["Notification"] = 0xEA8F,

        // Setting cards (the icons of the Qt cards in gui/pages/settings_page.py).
        ["History"] = 0xE81C,
        ["Code"] = 0xE943,
        ["Font"] = 0xE8D2,
        ["FontSize"] = 0xE8E9,
        ["Contact"] = 0xE77B,

        // Theme switch (the current mode is shown; the tool tip names the next one).
        ["Brightness"] = 0xE706,
        ["QuietHours"] = 0xE708,
        ["Monitor"] = 0xE7F4,

        // Chevrons.
        ["ChevronDown"] = 0xE70D,
        ["ChevronUp"] = 0xE70E,
        ["ChevronRight"] = 0xE76C,
        ["ChevronLeft"] = 0xE76B,

        // Status badges (StateMap.Glyph): a state is never a colour alone.
        ["StatusNeutral"] = 0xEA3A,
        ["StatusRunning"] = 0xE895,
        ["StatusPaused"] = 0xE769,
        ["StatusCompleted"] = 0xE73E,
        ["StatusFailed"] = 0xE783,
        ["StatusNeedsCheck"] = 0xE7BA,
    };

    /// <summary>Navigation entries and their icon (Qt: <c>gui/main_window.py</c> navigation; Terms and Components follow the component cards: BOOK / PACKAGE).</summary>
    private static readonly Dictionary<string, LineIconKind> NavIcons = new(StringComparer.Ordinal)
    {
        ["translation"] = LineIconKind.Edit,
        ["speech"] = LineIconKind.Microphone,
        ["online"] = LineIconKind.Film,
        ["submission"] = LineIconKind.Send,
        ["terms"] = LineIconKind.Book,
        ["components"] = LineIconKind.Package,
        ["settings"] = LineIconKind.Settings,
    };

    public static IReadOnlyCollection<string> Names => CodePoints.Keys;

    public static IReadOnlyDictionary<string, int> All => CodePoints;

    public static bool Contains(string name) => CodePoints.ContainsKey(name);

    /// <summary>The code point of <paramref name="name"/>; an unknown name is a programming error and throws.</summary>
    public static int CodePoint(string name) =>
        CodePoints.TryGetValue(name, out var value) ? value : throw new ArgumentException($"Unknown icon name '{name}'.", nameof(name));

    /// <summary>The one-character string to put in a FontIcon (or a TextBlock set in <see cref="FontFamilyName"/>).</summary>
    public static string Glyph(string name) => char.ConvertFromUtf32(CodePoint(name));

    public static IReadOnlyCollection<string> NavTags => NavIcons.Keys;

    public static bool TryGetNavIcon(string? tag, out LineIconKind kind)
    {
        kind = default;
        return tag is not null && NavIcons.TryGetValue(tag, out kind);
    }

    public static LineIconKind NavIcon(string tag) =>
        TryGetNavIcon(tag, out var kind) ? kind : throw new ArgumentException($"Navigation entry '{tag}' has no icon.", nameof(tag));
}
