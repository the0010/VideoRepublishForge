using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// Bottom status bar of a workspace page. The page sets <see cref="Summary"/> / <see cref="Detail"/> (what is going on, in words),
/// the progress (<see cref="ProgressVisible"/>, <see cref="ProgressValue"/> 0-100, <see cref="IsIndeterminate"/>, <see cref="IsPaused"/> /
/// <see cref="IsError"/> for the bar's colour), an optional <see cref="Extra"/> element and the single <see cref="PrimaryAction"/>
/// (start, or stop in the same place; the page swaps the content). The summary is a polite live region.
/// </summary>
public sealed partial class WorkspaceStatusBar : UserControl
{
    public static readonly DependencyProperty SummaryProperty = DependencyProperty.Register(
        nameof(Summary), typeof(string), typeof(WorkspaceStatusBar), new PropertyMetadata(string.Empty, (d, _) => ((WorkspaceStatusBar)d).ApplyText()));
    public static readonly DependencyProperty DetailProperty = DependencyProperty.Register(
        nameof(Detail), typeof(string), typeof(WorkspaceStatusBar), new PropertyMetadata(string.Empty, (d, _) => ((WorkspaceStatusBar)d).ApplyText()));
    public static readonly DependencyProperty ProgressVisibleProperty = DependencyProperty.Register(
        nameof(ProgressVisible), typeof(bool), typeof(WorkspaceStatusBar), new PropertyMetadata(false, (d, _) => ((WorkspaceStatusBar)d).ApplyProgress()));
    public static readonly DependencyProperty ProgressValueProperty = DependencyProperty.Register(
        nameof(ProgressValue), typeof(double), typeof(WorkspaceStatusBar), new PropertyMetadata(0.0, (d, _) => ((WorkspaceStatusBar)d).ApplyProgress()));
    public static readonly DependencyProperty IsIndeterminateProperty = DependencyProperty.Register(
        nameof(IsIndeterminate), typeof(bool), typeof(WorkspaceStatusBar), new PropertyMetadata(false, (d, _) => ((WorkspaceStatusBar)d).ApplyProgress()));
    public static readonly DependencyProperty IsPausedProperty = DependencyProperty.Register(
        nameof(IsPaused), typeof(bool), typeof(WorkspaceStatusBar), new PropertyMetadata(false, (d, _) => ((WorkspaceStatusBar)d).ApplyProgress()));
    public static readonly DependencyProperty IsErrorProperty = DependencyProperty.Register(
        nameof(IsError), typeof(bool), typeof(WorkspaceStatusBar), new PropertyMetadata(false, (d, _) => ((WorkspaceStatusBar)d).ApplyProgress()));
    public static readonly DependencyProperty ExtraProperty = DependencyProperty.Register(
        nameof(Extra), typeof(UIElement), typeof(WorkspaceStatusBar), new PropertyMetadata(null, (d, e) => { ((WorkspaceStatusBar)d).ExtraHost.Content = e.NewValue; ((WorkspaceStatusBar)d).ApplyMode(); }));
    public static readonly DependencyProperty PrimaryActionProperty = DependencyProperty.Register(
        nameof(PrimaryAction), typeof(UIElement), typeof(WorkspaceStatusBar), new PropertyMetadata(null, (d, e) => ((WorkspaceStatusBar)d).PrimaryHost.Content = e.NewValue));

    private StatusBarMode? _mode;

    public WorkspaceStatusBar()
    {
        InitializeComponent();
        ApplyMode();
    }

    public string Summary { get => (string)GetValue(SummaryProperty); set => SetValue(SummaryProperty, value); }
    public string Detail { get => (string)GetValue(DetailProperty); set => SetValue(DetailProperty, value); }
    public bool ProgressVisible { get => (bool)GetValue(ProgressVisibleProperty); set => SetValue(ProgressVisibleProperty, value); }

    /// <summary>0-100.</summary>
    public double ProgressValue { get => (double)GetValue(ProgressValueProperty); set => SetValue(ProgressValueProperty, value); }
    public bool IsIndeterminate { get => (bool)GetValue(IsIndeterminateProperty); set => SetValue(IsIndeterminateProperty, value); }
    public bool IsPaused { get => (bool)GetValue(IsPausedProperty); set => SetValue(IsPausedProperty, value); }
    public bool IsError { get => (bool)GetValue(IsErrorProperty); set => SetValue(IsErrorProperty, value); }
    public UIElement? Extra { get => (UIElement?)GetValue(ExtraProperty); set => SetValue(ExtraProperty, value); }
    public UIElement? PrimaryAction { get => (UIElement?)GetValue(PrimaryActionProperty); set => SetValue(PrimaryActionProperty, value); }

    /// <summary>The layout in use, from the bar's own width.</summary>
    public StatusBarMode Mode => _mode ?? StatusBarMode.Wide;

    private void ApplyText()
    {
        SummaryText.Text = Summary;
        DetailText.Text = Detail;
        DetailText.Visibility = string.IsNullOrEmpty(Detail) ? Visibility.Collapsed : Visibility.Visible;
    }

    private void ApplyProgress()
    {
        Progress.Visibility = ProgressVisible ? Visibility.Visible : Visibility.Collapsed;
        Progress.IsIndeterminate = IsIndeterminate;
        Progress.Value = Math.Clamp(ProgressValue, 0, 100);
        // ProgressBar shows the paused (amber) and error (red) colours itself; the state is also in the summary text.
        Progress.ShowPaused = IsPaused;
        Progress.ShowError = IsError;
    }

    private void OnFrameSizeChanged(object sender, SizeChangedEventArgs e)
    {
        var mode = LayoutMath.StatusBarModeFor(e.NewSize.Width);
        if (mode == _mode) return;
        _mode = mode;
        ApplyMode();
    }

    private void ApplyMode()
    {
        var mode = Mode;
        var hasExtra = Extra is not null;
        ExtraHost.Visibility = hasExtra ? Visibility.Visible : Visibility.Collapsed;
        switch (mode)
        {
            case StatusBarMode.Wide:
                Place(SummaryPanel, 0, 0, 1);
                Place(ExtraHost, 0, 1, 1);
                Place(PrimaryHost, 0, 2, 1);
                break;
            case StatusBarMode.Medium:
                Place(SummaryPanel, 0, 0, 2);
                Place(PrimaryHost, 0, 2, 1);
                Place(ExtraHost, 1, 0, 3);
                break;
            default:
                Place(SummaryPanel, 0, 0, 3);
                Place(ExtraHost, 1, 0, 3);
                Place(PrimaryHost, 2, 0, 3);
                break;
        }
        PrimaryHost.HorizontalAlignment = mode == StatusBarMode.Narrow ? HorizontalAlignment.Stretch : HorizontalAlignment.Right;
        // Rows do not use RowSpacing (an empty row would still add its gap): the second and third row carry their own top margin.
        ExtraHost.Margin = mode == StatusBarMode.Wide ? new Thickness(0) : new Thickness(0, 8, 0, 0);
        PrimaryHost.Margin = mode == StatusBarMode.Narrow ? new Thickness(0, 8, 0, 0) : new Thickness(0);
    }

    private static void Place(FrameworkElement element, int row, int column, int columnSpan)
    {
        Grid.SetRow(element, row);
        Grid.SetColumn(element, column);
        Grid.SetColumnSpan(element, columnSpan);
    }
}
