using System.Runtime.CompilerServices;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Animation;
using VideoRepublishForge.Frontend.Infrastructure;
using Windows.Foundation;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// Expands / collapses an element with a short height transition (the WinUI counterpart of gui/animated_visibility.py). Meant for
/// content the USER opens or closes (a drawer, a section); first construction, filtering and status changes do not animate.
///
/// * <c>AnimatedVisibility.IsShown</c> (attached): setting it on a loaded element animates; on an unloaded element it just sets
///   Visibility. Code can call <see cref="SetShown"/> to choose.
/// * Clicking again while it runs reverses from the CURRENT height instead of jumping.
/// * With "reduce motion" (PrototypeSettings.ReduceMotion) the change is immediate, and turning the preference on while a transition
///   runs finishes it at once (MotionPreference.RegisterDecoration), without touching the page transition.
/// </summary>
public static class AnimatedVisibility
{
    private static readonly TimeSpan Duration = TimeSpan.FromMilliseconds(160);

    public static readonly DependencyProperty IsShownProperty = DependencyProperty.RegisterAttached(
        "IsShown", typeof(bool), typeof(AnimatedVisibility), new PropertyMetadata(true, OnIsShownChanged));

    public static bool GetIsShown(DependencyObject element) => (bool)element.GetValue(IsShownProperty);
    public static void SetIsShown(DependencyObject element, bool value) => element.SetValue(IsShownProperty, value);

    private sealed class Running
    {
        public Storyboard? Board;
        public Action? Unregister;
        public Action? Finish;
        public SizeChangedEventHandler? Clip;
    }

    private static readonly ConditionalWeakTable<FrameworkElement, Running> States = new();

    private static void OnIsShownChanged(DependencyObject d, DependencyPropertyChangedEventArgs e)
    {
        if (d is FrameworkElement element) SetShown(element, (bool)e.NewValue, animate: element.IsLoaded);
    }

    /// <summary>Whether a transition of <paramref name="element"/> is running.</summary>
    public static bool IsAnimating(FrameworkElement element) => States.TryGetValue(element, out var state) && state.Board is not null;

    /// <summary>Shows or hides <paramref name="element"/> (Visibility), with the height transition when <paramref name="animate"/> and motion is allowed.</summary>
    public static void SetShown(FrameworkElement element, bool shown, bool animate = true)
    {
        var state = States.GetOrCreateValue(element);
        // Where a running transition is now: the reversal starts from there.
        double? current = state.Board is not null ? (double.IsNaN(element.Height) ? element.ActualHeight : element.Height) : null;
        Cancel(element, state);

        if (!animate || PrototypeSettings.ReduceMotion || !element.IsLoaded)
        {
            element.Visibility = shown ? Visibility.Visible : Visibility.Collapsed;
            return;
        }

        var visible = element.Visibility == Visibility.Visible;
        if (!shown && !visible) return;
        if (shown && visible && current is null) return;

        var from = current ?? (shown ? 0 : element.ActualHeight);
        double to;
        if (shown)
        {
            element.Visibility = Visibility.Visible;
            element.Height = double.NaN;
            var width = element.ActualWidth > 0 ? element.ActualWidth : (element.Parent as FrameworkElement)?.ActualWidth ?? double.PositiveInfinity;
            element.Measure(new Size(width, double.PositiveInfinity));
            to = element.DesiredSize.Height;
        }
        else
        {
            to = 0;
        }
        if (Math.Abs(to - from) < 1)
        {
            element.Height = double.NaN;
            element.Visibility = shown ? Visibility.Visible : Visibility.Collapsed;
            return;
        }

        void Finish()
        {
            Cancel(element, state);
            element.Height = double.NaN;
            element.Visibility = shown ? Visibility.Visible : Visibility.Collapsed;
        }

        element.Height = from;
        state.Clip = (_, _) => element.Clip = new RectangleGeometry { Rect = new Rect(0, 0, element.ActualWidth, element.ActualHeight) };
        element.SizeChanged += state.Clip;
        element.Clip = new RectangleGeometry { Rect = new Rect(0, 0, Math.Max(element.ActualWidth, 1), Math.Max(from, 0)) };

        var animation = new DoubleAnimation
        {
            From = from,
            To = to,
            Duration = new Duration(Duration),
            EnableDependentAnimation = true,
            EasingFunction = new CubicEase { EasingMode = EasingMode.EaseOut },
        };
        Storyboard.SetTarget(animation, element);
        Storyboard.SetTargetProperty(animation, "Height");
        var board = new Storyboard();
        board.Children.Add(animation);
        board.Completed += (_, _) => { if (ReferenceEquals(state.Board, board)) Finish(); };
        state.Board = board;
        state.Finish = Finish;
        state.Unregister = PrototypeSettings.Motion.RegisterDecoration(Finish);
        board.Begin();
    }

    private static void Cancel(FrameworkElement element, Running state)
    {
        var board = state.Board;
        state.Board = null;
        state.Finish = null;
        state.Unregister?.Invoke();
        state.Unregister = null;
        if (state.Clip is not null) { element.SizeChanged -= state.Clip; state.Clip = null; element.Clip = null; }
        board?.Stop();
    }
}
