namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>How the workspace status bar arranges itself (docs: wide / medium / narrow, like the Qt speech status row).</summary>
public enum StatusBarMode { Wide, Medium, Narrow }

/// <summary>
/// Layout decisions of the shared widgets as plain functions, without any WinUI type (the tests project links this file as it is).
/// Widths are logical pixels of the widget itself, not of the window.
/// </summary>
public static class LayoutMath
{
    /// <summary>At or above this width the status bar is one row (summary | extra | primary action).</summary>
    public const double StatusBarWideWidth = 900;

    /// <summary>At or above this width (and below wide) the extra slot moves to a second row.</summary>
    public const double StatusBarMediumWidth = 640;

    /// <summary>Below this width a setting row puts its control under the text (Qt: the wrapped card sizer).</summary>
    public const double SettingRowStackWidth = 560;

    /// <summary>Below this width the page header puts its actions under the title.</summary>
    public const double HeaderStackWidth = 560;

    public static StatusBarMode StatusBarModeFor(double width) =>
        double.IsNaN(width) || width >= StatusBarWideWidth ? StatusBarMode.Wide
        : width >= StatusBarMediumWidth ? StatusBarMode.Medium : StatusBarMode.Narrow;

    public static bool SettingRowStacked(double width) => !double.IsNaN(width) && width > 0 && width < SettingRowStackWidth;

    public static bool HeaderActionsBelow(double width) => !double.IsNaN(width) && width > 0 && width < HeaderStackWidth;

    /// <summary>Below this width of the settings area the two-level list folds into a box in the content header (Metrics: VrfCompactContentWidth).</summary>
    public const double SettingsNavCompactWidth = 760;

    public static bool SettingsNavCompact(double width) => !double.IsNaN(width) && width > 0 && width < SettingsNavCompactWidth;
}

/// <summary>
/// Line breaking of the wrap panel on one axis: items are placed one after another along the main axis and a new line starts when
/// the next item would not fit. An item wider than the line sits alone on its line (it is never dropped or squeezed here).
/// </summary>
public static class WrapLayout
{
    /// <summary>Where item <see cref="Index"/> goes; <see cref="LineCross"/> is the cross size of its line (the slot its own alignment works in).</summary>
    public readonly record struct Placement(int Index, double Main, double Cross, double LineCross);

    public readonly record struct Result(IReadOnlyList<Placement> Placements, double MainExtent, double CrossExtent);

    /// <param name="sizes">(main, cross) size of each item that takes part (collapsed items are left out by the caller).</param>
    /// <param name="availableMain">Length of a line; infinity or NaN = never wrap.</param>
    public static Result Arrange(IReadOnlyList<(double Main, double Cross)> sizes, double availableMain, double mainSpacing, double crossSpacing)
    {
        var unlimited = double.IsInfinity(availableMain) || double.IsNaN(availableMain);
        var mains = new double[sizes.Count];
        var lineOf = new int[sizes.Count];
        var lineCrossSizes = new List<double>();
        double mainUsed = 0, widest = 0;
        var inLine = 0;
        for (var i = 0; i < sizes.Count; i++)
        {
            var (main, cross) = sizes[i];
            if (inLine > 0 && !unlimited && mainUsed + mainSpacing + main > availableMain + 0.01)
            {
                widest = Math.Max(widest, mainUsed);
                mainUsed = 0;
                inLine = 0;
            }
            if (inLine == 0) lineCrossSizes.Add(0);
            var position = inLine == 0 ? 0 : mainUsed + mainSpacing;
            mains[i] = position;
            mainUsed = position + main;
            lineOf[i] = lineCrossSizes.Count - 1;
            lineCrossSizes[^1] = Math.Max(lineCrossSizes[^1], cross);
            inLine++;
        }
        widest = Math.Max(widest, mainUsed);

        var lineOffsets = new double[lineCrossSizes.Count];
        double offset = 0;
        for (var line = 0; line < lineCrossSizes.Count; line++)
        {
            lineOffsets[line] = offset;
            offset += lineCrossSizes[line] + crossSpacing;
        }
        var placements = new List<Placement>(sizes.Count);
        for (var i = 0; i < sizes.Count; i++)
            placements.Add(new Placement(i, mains[i], lineOffsets[lineOf[i]], lineCrossSizes[lineOf[i]]));
        var crossExtent = lineCrossSizes.Count == 0 ? 0 : offset - crossSpacing;
        return new Result(placements, widest, crossExtent);
    }
}
