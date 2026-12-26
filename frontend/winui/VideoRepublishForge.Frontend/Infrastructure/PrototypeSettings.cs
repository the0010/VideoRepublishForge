using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media.Animation;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// In-memory prototype preferences. They are synthetic: nothing is read from or written to the
/// real user configuration, QSettings, ui_settings.json or local_data (plan section 6, P1 item 2).
/// Resets on every start.
/// </summary>
internal static class PrototypeSettings
{
    public static ElementTheme Theme { get; set; } = ElementTheme.Default;

    /// <summary>Mirrors the "reduce motion" preference: decorative transitions end immediately.</summary>
    public static MotionPreference Motion { get; } = new();
    public static bool ReduceMotion { get => Motion.ReduceMotion; set => Motion.Apply(value); }

    /// <summary>Saved value of the surface opacity preference (percent). P1 does not apply it.</summary>
    public static int SurfaceOpacityPercent { get; set; } = 100;

    /// <summary>Page transition used by the navigation frame (decorative, ~150 ms by default of the platform).</summary>
    public static NavigationTransitionInfo CreateNavigationTransition()
    {
        return ReduceMotion
            ? new SuppressNavigationTransitionInfo()
            : new EntranceNavigationTransitionInfo();
    }
}
