using Microsoft.UI.Input;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// Draggable column divider. Pointer-capture based (no Thumb template dependency).
/// Mouse/pen/touch only; keyboard column resizing is an open item in the prototype notes.
/// </summary>
public sealed partial class ColumnResizeGrip : UserControl
{
    private bool _dragging;
    private double _lastX;

    public event EventHandler<double>? DragDelta;

    public ColumnResizeGrip()
    {
        InitializeComponent();

        ProtectedCursor = InputSystemCursor.Create(InputSystemCursorShape.SizeWestEast);

        PointerPressed += OnPointerPressed;
        PointerMoved += OnPointerMoved;
        PointerReleased += OnPointerReleased;
        PointerCaptureLost += (_, _) => _dragging = false;
    }

    private void OnPointerPressed(object sender, PointerRoutedEventArgs e)
    {
        _dragging = CapturePointer(e.Pointer);
        _lastX = e.GetCurrentPoint(null).Position.X;
        e.Handled = true;
    }

    private void OnPointerMoved(object sender, PointerRoutedEventArgs e)
    {
        if (!_dragging)
        {
            return;
        }

        var x = e.GetCurrentPoint(null).Position.X;
        var delta = x - _lastX;
        _lastX = x;
        if (delta != 0)
        {
            DragDelta?.Invoke(this, delta);
        }

        e.Handled = true;
    }

    private void OnPointerReleased(object sender, PointerRoutedEventArgs e)
    {
        _dragging = false;
        ReleasePointerCapture(e.Pointer);
        e.Handled = true;
    }
}
