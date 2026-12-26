using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Central owner of the brush instances that <see cref="Appearance"/> re-colours and re-opacifies IN PLACE. It replaces the
/// old lookup of a merged dictionary by a substring of its <c>Source</c> (which breaks as soon as the theme file is split):
/// the Light/Dark theme dictionaries of Palette.xaml carry a <see cref="PaletteMarker"/> entry and the ones of ControlMap.xaml a
/// <see cref="ControlMapMarker"/> entry, and are found by that marker wherever they are merged.
///
/// ControlMap.xaml aliases native control resource keys (ButtonBackground, TextControlBorderBrush, ...) onto the Palette brushes with
/// <c>StaticResource</c>, so one brush instance is the source of many keys and changing it once changes every control. The control
/// templates of XamlControlsResources resolve their own internal aliases and never see an app-level copy of a key that was not mapped,
/// which is why <see cref="LibraryBrushes"/> still reaches into that dictionary for the few accent keys that are not mapped.
/// </summary>
internal static class TokenRegistry
{
    public const string PaletteMarker = "VrfPaletteMarker";
    public const string ControlMapMarker = "VrfControlMapMarker";

    private static readonly string[] ThemeNames = { "Light", "Dark" };
    private static readonly List<(string Theme, ResourceDictionary Dictionary)> Palette = new();
    private static readonly List<(string Theme, ResourceDictionary Dictionary)> ControlMap = new();
    private static readonly List<(string Theme, ResourceDictionary Dictionary)> Library = new();
    private static bool _built;

    /// <summary>Collects the theme dictionaries once; safe to call again (it does nothing after the first call).</summary>
    public static void Build()
    {
        if (_built) return;
        _built = true;
        foreach (var merged in Application.Current.Resources.MergedDictionaries)
        {
            var isLibrary = merged is XamlControlsResources;
            foreach (var name in isLibrary ? new[] { "Default", "Light", "Dark" } : ThemeNames)
            {
                if (!merged.ThemeDictionaries.TryGetValue(name, out var theme) || theme is not ResourceDictionary dictionary) continue;
                if (isLibrary) Library.Add((name, dictionary));
                else if (dictionary.ContainsKey(PaletteMarker)) Palette.Add((name, dictionary));
                else if (dictionary.ContainsKey(ControlMapMarker)) ControlMap.Add((name, dictionary));
            }
        }
    }

    /// <summary>The Palette brush for <paramref name="key"/> in the Light or Dark dictionary, or null.</summary>
    public static SolidColorBrush? Get(string key, string theme)
    {
        Build();
        foreach (var (name, dictionary) in Palette)
            if (name == theme && dictionary.TryGetValue(key, out var value) && value is SolidColorBrush brush) return brush;
        return null;
    }

    /// <summary>Every Light/Dark instance of the key in Palette.xaml and (for literal brushes that are not aliases) ControlMap.xaml.</summary>
    public static IEnumerable<SolidColorBrush> Brushes(string key)
    {
        Build();
        foreach (var (_, dictionary) in Palette)
            if (dictionary.TryGetValue(key, out var value) && value is SolidColorBrush brush) yield return brush;
        foreach (var (_, dictionary) in ControlMap)
            if (dictionary.TryGetValue(key, out var value) && value is SolidColorBrush brush) yield return brush;
    }

    /// <summary>The copies XamlControlsResources keeps for a key: library templates resolve their aliases there, not in the app dictionaries.</summary>
    public static IEnumerable<SolidColorBrush> LibraryBrushes(string key)
    {
        Build();
        foreach (var (_, dictionary) in Library)
            if (dictionary.TryGetValue(key, out var value) && value is SolidColorBrush brush) yield return brush;
    }

    public static void Each(string key, Action<SolidColorBrush> change)
    {
        foreach (var brush in Brushes(key)) change(brush);
    }

    /// <summary>Like <see cref="Each"/> but also the library copies (accent keys that ControlMap does not alias).</summary>
    public static void EachWithLibrary(string key, Action<SolidColorBrush> change)
    {
        foreach (var brush in Brushes(key)) change(brush);
        foreach (var brush in LibraryBrushes(key)) change(brush);
    }

    public static void SetOpacity(IEnumerable<string> keys, double opacity)
    {
        foreach (var key in keys) Each(key, brush => brush.Opacity = opacity);
    }

    /// <summary>
    /// Self check, reported by <c>App</c> to stderr when it is asked for (VRF_THEME_SELFCHECK=1): the Light and Dark dictionaries of
    /// Palette.xaml and ControlMap.xaml were both found, every brush of <see cref="TokenGroups"/> exists in each palette dictionary, and
    /// every literal ControlMap brush exists. That the aliases of ControlMap are the SAME brush instances as the palette brushes cannot be
    /// read back reliably through the WinRT dictionary (the lookup hands out resolved copies of aliases), so that is covered by
    /// tests/frontend_bridge/test_frontend_sources.py (every alias target exists, Light and Dark are identical) and was confirmed on
    /// screen by recolouring and re-opacifying a palette brush at run time. An empty list means the resources were found.
    /// </summary>
    public static IReadOnlyList<string> Verify()
    {
        Build();
        var issues = new List<string>();
        if (Palette.Count != 2) issues.Add($"palette dictionaries found: {Palette.Count} (expected Light and Dark)");
        if (ControlMap.Count != 2) issues.Add($"control map dictionaries found: {ControlMap.Count} (expected Light and Dark)");
        foreach (var (theme, dictionary) in Palette)
            foreach (var key in TokenGroups.AllGroupKeys)
                if (!dictionary.TryGetValue(key, out var value) || value is not SolidColorBrush) issues.Add($"palette {theme} lacks brush {key}");
        foreach (var (theme, dictionary) in ControlMap)
            foreach (var key in TokenGroups.LiteralControlMapKeys)
                if (!dictionary.TryGetValue(key, out var value) || value is not SolidColorBrush) issues.Add($"control map {theme} lacks brush {key}");
        return issues;
    }
}
