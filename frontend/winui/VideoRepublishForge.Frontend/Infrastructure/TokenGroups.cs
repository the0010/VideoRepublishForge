namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Which palette brushes receive which user opacity (docs/ui-design-guide.md, "视觉与材质"). Pure data with no WinUI types so the unit
/// tests can compile it; <see cref="Appearance"/> applies the values, <see cref="TokenRegistry"/> finds the brush instances.
///
/// Only FILL brushes appear here. Text, muted text, icons, lines/borders, the accent colour itself, selection indicators, focus
/// lines, the on-accent text, the danger/warning/success foregrounds, the status badge foregrounds and the dialog fill are never in a
/// group: they stay opaque whatever the user chose. A brush never belongs to two groups, so no opacity is applied twice to one surface.
/// </summary>
internal static class TokenGroups
{
    /// <summary>Navigation, cards, tables: the "foreground surface" opacity.</summary>
    public static readonly string[] Surface =
    {
        "VrfSurfaceBrush", "VrfSidebarBrush",
    };

    /// <summary>Buttons, inputs, combo boxes, tabs, list/nav/pane-row hover and selection, soft accent, badge backgrounds: the "control" opacity.</summary>
    public static readonly string[] Control =
    {
        "VrfControlFillBrush", "VrfControlFillHoverBrush", "VrfControlFillPressedBrush", "VrfControlFillDisabledBrush",
        "VrfSelectedFillBrush", "VrfHoverFillBrush", "VrfPaneRowSelectedBrush", "VrfPaneRowHoverBrush",
        "VrfAccentSoftBrush", "VrfDangerSoftBrush",
        "VrfStateNeutralBgBrush", "VrfStateRunningBgBrush", "VrfStatePausedBgBrush", "VrfStateCompletedBgBrush", "VrfStateFailedBgBrush",
    };

    /// <summary>
    /// Fill of the accent button (rest, hover, pressed). Follows the control opacity like every button fill, but never below
    /// <see cref="AccentFillFloor"/>: see <see cref="AccentFillOpacity"/>.
    /// </summary>
    public static readonly string[] AccentFill =
    {
        "VrfAccentFillBrush", "VrfAccentFillHoverBrush", "VrfAccentFillPressedBrush",
    };

    /// <summary>
    /// Every popup surface that opens from the main window: flyouts, menus and sub-menus, combo-box drop-downs, the auto-suggest list, the
    /// number-box spin popup, the text-box context menu and date / time flyouts (all aliased onto this one brush in ControlMap.xaml): the "popup" opacity.
    /// Menus and command-bar flyouts have the library's own system blur under this fill; <c>PopupBackdrop</c> puts the same blur under the
    /// combo-box, suggestion, spin and plain flyout popups, and only reads this brush (it never writes its colour or Opacity).
    /// </summary>
    public static readonly string[] Popup =
    {
        "VrfPopupFillBrush",
    };

    /// <summary>Palette brushes that must stay opaque (checked by the unit tests: no overlap with any group).</summary>
    public static readonly string[] AlwaysOpaque =
    {
        "VrfAppBackgroundBrush", "VrfTextBrush", "VrfMutedBrush", "VrfLineBrush", "VrfHoverBrush", "VrfSelectedBrush",
        "VrfAccentBrush", "VrfAccentHoverBrush", "VrfAccentPressedBrush", "VrfOnAccentBrush",
        "VrfDangerBrush", "VrfDangerForegroundBrush", "VrfWarningBrush", "VrfSuccessBrush", "VrfDialogFillBrush",
        "VrfStateNeutralFgBrush", "VrfStateRunningFgBrush", "VrfStatePausedFgBrush", "VrfStateCompletedFgBrush", "VrfStateFailedFgBrush",
    };

    /// <summary>
    /// Every brush the palette must define in Light and Dark: the three groups plus the opaque ones. ("VrfAccentHoverBrush" and
    /// "VrfAccentPressedBrush" carry their translucency in the colour, 0.9 and 0.8 alpha, never in Opacity.)
    /// </summary>
    public static IEnumerable<string> AllGroupKeys => Surface.Concat(Control).Concat(AccentFill).Concat(Popup).Concat(AlwaysOpaque);

    /// <summary>ControlMap brushes that are literal values, not aliases of a palette brush.</summary>
    public static readonly HashSet<string> LiteralControlMapKeys = new() { "NavigationViewContentBackground" };

    /// <summary>
    /// The lowest opacity the accent button fill gets. The button text is the on-accent colour, so a fill that vanishes at control opacity 0
    /// would leave light text on a light page; keeping 85 % of the fill keeps the 4.5:1 contrast of the text (acceptance matrix, item 5).
    /// </summary>
    public const double AccentFillFloor = 0.85;

    /// <summary>The opacity applied to the accent fill group for a control opacity of 0..1.</summary>
    public static double AccentFillOpacity(double control) => Math.Max(Math.Clamp(control, 0, 1), AccentFillFloor);
}
