using Microsoft.UI.Dispatching;
using Windows.UI.ViewManagement;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// What the system says about appearance, and a single UI-thread event when it changes: the light/dark app mode (UISettings colour
/// values), the "transparency effects" switch and high contrast. <c>ColorValuesChanged</c> and <c>HighContrastChanged</c> arrive on
/// arbitrary threads, sometimes several in a row, so the event is marshalled to the dispatcher queue and coalesced.
/// </summary>
internal static class SystemAppearance
{
    private static UISettings? _ui;
    private static AccessibilitySettings? _accessibility;
    private static DispatcherQueue? _queue;
    private static int _pending;

    /// <summary>Raised on the UI thread after the system theme, transparency or high contrast changed.</summary>
    public static event Action? Changed;

    /// <summary>Starts watching (call once on the UI thread); a second call does nothing. Best effort: a missing API just never raises.</summary>
    public static void Start(DispatcherQueue queue)
    {
        if (_queue is not null) return;
        _queue = queue;
        try
        {
            _ui = new UISettings();
            _ui.ColorValuesChanged += (_, _) => Notify();
        }
        catch (Exception) { _ui = null; }
        try
        {
            _accessibility = new AccessibilitySettings();
            _accessibility.HighContrastChanged += (_, _) => Notify();
        }
        catch (Exception) { _accessibility = null; }
    }

    private static void Notify()
    {
        // Several events usually arrive together: the first one schedules a single notification, the rest are dropped.
        if (Interlocked.Exchange(ref _pending, 1) == 1) return;
        var queue = _queue;
        if (queue is null || !queue.TryEnqueue(() => { Interlocked.Exchange(ref _pending, 0); Changed?.Invoke(); }))
            Interlocked.Exchange(ref _pending, 0);
    }

    /// <summary>True when the system app mode is dark (UISettings background colour); false when unknown.</summary>
    public static bool IsSystemDark
    {
        get
        {
            try
            {
                var background = (_ui ??= new UISettings()).GetColorValue(UIColorType.Background);
                return !AppearanceMath.IsLightColor(background.R, background.G, background.B);
            }
            catch (Exception) { return false; }
        }
    }

    /// <summary>The system "transparency effects" switch (Settings > Personalization > Colors); true when it cannot be read.</summary>
    public static bool TransparencyEnabled
    {
        get
        {
            try { return (_ui ??= new UISettings()).AdvancedEffectsEnabled; }
            catch (Exception) { return true; }
        }
    }

    public static bool HighContrast => WindowChrome.IsHighContrast();
}
