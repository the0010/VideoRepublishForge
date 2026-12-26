using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// The column header of a subtitle table. It follows a <see cref="ColumnLayout"/> (the shared one unless a page gives its own with
/// <see cref="Layout"/>) and its grips resize the columns of header and rows together.
/// </summary>
public sealed partial class SubtitleHeaderControl : UserControl
{
    private ColumnLayout _layout = ColumnLayout.Shared;

    public SubtitleHeaderControl()
    {
        InitializeComponent();

        GripIndex.DragDelta += (_, dx) => _layout.ResizeIndex(dx);
        GripTime.DragDelta += (_, dx) => _layout.ResizeTime(dx);
        GripSource.DragDelta += (_, dx) => _layout.ResizeSourceBoundary(dx, HeaderGrid.ActualWidth);

        Loaded += (_, _) =>
        {
            _layout.Changed -= OnLayoutChanged;
            _layout.Changed += OnLayoutChanged;
            ApplyColumns();
        };
        Unloaded += (_, _) => _layout.Changed -= OnLayoutChanged;
    }

    /// <summary>The column widths this header follows.</summary>
    public ColumnLayout Layout
    {
        get => _layout;
        set
        {
            _layout.Changed -= OnLayoutChanged;
            _layout = value;
            _layout.Changed += OnLayoutChanged;
            ApplyColumns();
        }
    }

    private void OnLayoutChanged(object? sender, EventArgs e) => ApplyColumns();

    private void ApplyColumns()
    {
        ColIndex.Width = new GridLength(_layout.IndexPx);
        ColTime.Width = new GridLength(_layout.TimePx);
        ColSource.Width = new GridLength(_layout.SourceWeight, GridUnitType.Star);
        ColTranslation.Width = new GridLength(_layout.TranslationWeight, GridUnitType.Star);
    }
}
