namespace VideoRepublishForge.Frontend.ViewModels;

/// <summary>
/// Shared column widths of a subtitle grid (header and every row follow it).
/// Row number and time code columns are pixel widths; source and translation share the
/// remaining width by star weights, so the grid keeps filling the window when it is resized.
/// The synthetic prototype uses <see cref="Shared"/>; the translation page owns an instance of its own with narrower defaults
/// (its time column holds two short stacked time codes) and the user's drag changes only that page's table.
/// </summary>
public sealed class ColumnLayout
{
    public static ColumnLayout Shared { get; } = new();

    public ColumnLayout(double indexPx = 56, double timePx = 176)
    {
        IndexPx = indexPx;
        TimePx = timePx;
    }

    public double IndexPx { get; private set; }

    public double TimePx { get; private set; }

    public double SourceWeight { get; private set; } = 1;

    public double TranslationWeight { get; private set; } = 1;

    public event EventHandler? Changed;

    public void ResizeIndex(double delta)
    {
        IndexPx = Math.Clamp(IndexPx + delta, 40, 120);
        Changed?.Invoke(this, EventArgs.Empty);
    }

    public void ResizeTime(double delta)
    {
        TimePx = Math.Clamp(TimePx + delta, 96, 320);
        Changed?.Invoke(this, EventArgs.Empty);
    }

    public void ResizeSourceBoundary(double delta, double totalWidth)
    {
        var flexible = totalWidth - IndexPx - TimePx;
        if (flexible < 200)
        {
            return;
        }

        var sum = SourceWeight + TranslationWeight;
        var sourcePx = SourceWeight / sum * flexible + delta;
        var ratio = Math.Clamp(sourcePx / flexible, 0.15, 0.85);
        SourceWeight = ratio;
        TranslationWeight = 1 - ratio;
        Changed?.Invoke(this, EventArgs.Empty);
    }
}
