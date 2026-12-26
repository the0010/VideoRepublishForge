using Microsoft.UI.Input;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Animation;
using VideoRepublishForge.Frontend.Infrastructure;
using Windows.System;
using Windows.UI.Core;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// The settings page's two-level navigation, self-written (Q2 of the parity plan) so the application's "reduce motion" switch and the keyboard rules of the
/// UI guide apply exactly. <see cref="SettingsNavModel"/> decides; this control draws rows, moves the indicator, opens and closes the categories, scrolls and
/// moves the focus. Rows are real buttons (names for screen readers), only the one with the focus ring is a tab stop.
/// </summary>
public sealed partial class SettingsNavigation : UserControl
{
    private const int SlideMs = 200;

    private readonly SettingsNavModel _model = new();
    private readonly Dictionary<NavRow, Button> _buttons = new();
    private readonly Dictionary<NavRow, TextBlock> _labels = new();
    private readonly Dictionary<NavGroup, StackPanel> _bodies = new();
    private readonly Dictionary<NavGroup, RotateTransform> _chevrons = new();
    private readonly Dictionary<DependencyObject, Action> _running = new();
    private NavReveal? _pendingReveal;
    private double? _scrollGoal;
    private bool _built;

    public SettingsNavigation()
    {
        InitializeComponent();
    }

    /// <summary>The state machine (the tests drive the same class).</summary>
    public SettingsNavModel Model => _model;

    /// <summary>Raised when the current route changed (by the keyboard, a click or <see cref="SelectRoute"/>).</summary>
    public event Action<string>? RouteChanged;

    public string? CurrentRoute => _model.CurrentRoute;

    /// <summary>Fills the list: categories with their (key, title) routes. Call once, before the first <see cref="SelectRoute"/>.</summary>
    public void Build(IEnumerable<(string Category, IEnumerable<(string Key, string Title)> Routes)> categories, string? openCategoryOnly = null)
    {
        if (_built) throw new InvalidOperationException("The navigation is built once.");
        _built = true;
        foreach (var (category, routes) in categories)
        {
            _model.AddGroup(category, expanded: openCategoryOnly is null || openCategoryOnly == category);
            foreach (var (key, title) in routes) _model.AddRoute(key, title);
        }
        foreach (var group in _model.Groups) Rows.Children.Add(BuildGroup(group));
        RefreshRows();
        PlaceIndicator(animate: false);
    }

    /// <summary>Selects a route from code (the content switches, the category opens, the list scrolls to it); the focus is not taken.</summary>
    public void SelectRoute(string key) => Apply(_model.SelectRoute(key), focus: false);

    /// <summary>
    /// A dot after the title of a route whose content holds something unsaved that the route's own save bar does not show (the terms drafts live in the
    /// table editors, not in the settings save bar). The accessible name says it as well.
    /// </summary>
    public void MarkRoute(string key, bool marked)
    {
        foreach (var row in _model.Groups.SelectMany(group => group.Routes))
        {
            if (row.Key != key || !_labels.TryGetValue(row, out var label) || !_buttons.TryGetValue(row, out var button)) continue;
            label.Text = marked ? row.Title + " ●" : row.Title;
            AutomationProperties.SetName(button, marked ? row.Title + "，有未保存的修改" : row.Title);
        }
    }

    /// <summary>Ctrl+PageDown / Ctrl+PageUp: the next or previous route across categories. False at both ends.</summary>
    public bool MoveRoute(int step)
    {
        var result = _model.MoveRoute(step);
        if (!result.Handled) return false;
        Apply(result, focus: ContainsFocus());
        return true;
    }

    /// <summary>Puts the keyboard focus on the row that carries the focus ring (the page does this when Ctrl+PageDown moved the route away from a content control).</summary>
    public void FocusList()
    {
        if (_model.EffectiveFocusRow() is { } row && _buttons.TryGetValue(row, out var button)) button.Focus(FocusState.Keyboard);
    }

    private bool ContainsFocus() =>
        XamlRoot is not null && FocusManager.GetFocusedElement(XamlRoot) is DependencyObject element && IsInside(element);

    private bool IsInside(DependencyObject element)
    {
        for (var node = element; node is not null; node = VisualTreeHelper.GetParent(node))
            if (ReferenceEquals(node, this)) return true;
        return false;
    }

    // ---- building -------------------------------------------------------------------------------------------------------------

    private FrameworkElement BuildGroup(NavGroup group)
    {
        var stack = new StackPanel();
        stack.Children.Add(BuildRow(group.Header));
        var body = new StackPanel { Visibility = group.Expanded ? Visibility.Visible : Visibility.Collapsed };
        foreach (var route in group.Routes) body.Children.Add(BuildRow(route));
        _bodies[group] = body;
        stack.Children.Add(body);
        return stack;
    }

    private Button BuildRow(NavRow row)
    {
        var text = new TextBlock
        {
            Text = row.Title, Style = (Style)Application.Current.Resources["VrfBodyTextStyle"], TextTrimming = TextTrimming.CharacterEllipsis,
            TextWrapping = TextWrapping.NoWrap, VerticalAlignment = VerticalAlignment.Center,
            FontSize = (double)Application.Current.Resources[row.IsHeader ? "VrfNavHeaderFontSize" : "VrfNavRowFontSize"],
        };
        var face = new Grid { ColumnSpacing = 8 };
        if (row.IsHeader)
        {
            face.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            face.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            var chevron = IconBinding.Glyph("ChevronRight", 11);
            var rotate = new RotateTransform { Angle = row.Group.Expanded ? 90 : 0 };
            chevron.RenderTransformOrigin = new Windows.Foundation.Point(0.5, 0.5);
            chevron.RenderTransform = rotate;
            _chevrons[row.Group] = rotate;
            face.Children.Add(chevron);
            Grid.SetColumn(text, 1);
            text.FontWeight = Microsoft.UI.Text.FontWeights.SemiBold;
        }
        else
        {
            face.Margin = new Thickness((double)Application.Current.Resources["VrfNavRowIndent"], 0, 0, 0);
        }
        face.Children.Add(text);
        var button = new Button
        {
            Content = face, Style = (Style)Resources["NavRowStyle"],
            Height = row.IsHeader ? SettingsNavModel.HeaderHeight : SettingsNavModel.RowHeight,
        };
        AutomationProperties.SetName(button, row.Title);
        button.Click += (_, _) => Apply(_model.Click(row), focus: true);
        _buttons[row] = button;
        _labels[row] = text;
        return button;
    }

    // ---- showing the model --------------------------------------------------------------------------------------------------------

    private void Apply(NavResult result, bool focus)
    {
        foreach (var group in result.ExpandChanged) ShowGroup(group);
        RefreshRows();
        PlaceIndicator(animate: true);
        if (result.Reveal is { } reveal) Reveal(reveal, delayed: result.ExpandChanged.Count > 0 && !PrototypeSettings.ReduceMotion);
        if (focus) FocusList();
        if (result.SelectedRoute is { } key) RouteChanged?.Invoke(key);
    }

    private void ShowGroup(NavGroup group)
    {
        var body = _bodies[group];
        AnimatedVisibility.SetShown(body, group.Expanded, animate: IsLoaded);
        if (_chevrons.TryGetValue(group, out var rotate)) AnimateTo(rotate, "Angle", group.Expanded ? 90 : 0, 160);
    }

    /// <summary>The visible side of the model: selected fill and weight, one tab stop, names and states for screen readers.</summary>
    private void RefreshRows()
    {
        var focusRow = _model.EffectiveFocusRow();
        foreach (var group in _model.Groups)
        {
            foreach (var row in new[] { group.Header }.Concat(group.Routes))
            {
                var button = _buttons[row];
                var selected = !row.IsHeader && ReferenceEquals(row, _model.CurrentRow);
                var style = (Style)Resources[selected ? "NavRowSelectedStyle" : "NavRowStyle"];
                if (!ReferenceEquals(button.Style, style)) button.Style = style;
                button.IsTabStop = ReferenceEquals(row, focusRow);
                if (!row.IsHeader) _labels[row].FontWeight = selected ? Microsoft.UI.Text.FontWeights.SemiBold : Microsoft.UI.Text.FontWeights.Normal;
                button.IsEnabled = row.Enabled;
                AutomationProperties.SetItemStatus(button, row.IsHeader ? (group.Expanded ? "已展开" : "已收起") : selected ? "当前项" : string.Empty);
            }
        }
    }

    // ---- indicator, animations, scrolling -------------------------------------------------------------------------------------------

    private void PlaceIndicator(bool animate)
    {
        if (_model.CurrentRow is not { } row) { Indicator.Visibility = Visibility.Collapsed; return; }
        // A route in a closed category is shown at its header (the model's extent says so).
        var (top, bottom) = _model.Extent(row);
        var target = top + (bottom - top - Indicator.Height) / 2;
        var first = Indicator.Visibility != Visibility.Visible;
        Indicator.Visibility = Visibility.Visible;
        // The list has 4 px of padding at the top; the model's extents already include it, and the canvas sits inside that padding box.
        target -= SettingsNavModel.ContentPad;
        if (first || !animate || !IsLoaded) { Cancel(IndicatorShift); IndicatorShift.Y = target; return; }
        AnimateTo(IndicatorShift, "Y", target, SlideMs);
    }

    private void Reveal(NavReveal reveal, bool delayed)
    {
        _pendingReveal = reveal;
        if (!delayed) { ApplyReveal(); return; }
        // Let the opening category reach its full height first, so the scroll range is there.
        var timer = DispatcherQueue.CreateTimer();
        timer.Interval = TimeSpan.FromMilliseconds(190);
        timer.IsRepeating = false;
        timer.Tick += (_, _) => ApplyReveal();
        timer.Start();
    }

    private void ApplyReveal()
    {
        if (_pendingReveal is not { } reveal) return;
        if (View.ViewportHeight <= 0) return;   // not laid out yet: OnViewSizeChanged tries again
        var position = _scrollGoal ?? View.VerticalOffset;
        var target = _model.ScrollTarget(reveal, View.ViewportHeight, position);
        _pendingReveal = null;
        if (target is null) { _scrollGoal = null; return; }
        _scrollGoal = target;
        View.ChangeView(null, target, null, disableAnimation: PrototypeSettings.ReduceMotion || !IsLoaded);
    }

    private void OnViewSizeChanged(object sender, SizeChangedEventArgs e)
    {
        _scrollGoal = null;
        if (_pendingReveal is null && _model.CurrentRow is { } row) _pendingReveal = new NavReveal(row, row);
        ApplyReveal();
    }

    /// <summary>
    /// Animates a transform property (a decoration: "reduce motion" ends it at once, and a new animation of the same target replaces the running one
    /// from its current value).
    /// </summary>
    private void AnimateTo(DependencyObject target, string property, double to, int milliseconds)
    {
        Cancel(target);
        if (PrototypeSettings.ReduceMotion || !IsLoaded) { SetValue(target, property, to); return; }
        var from = target is TranslateTransform t && property == "Y" ? t.Y : target is RotateTransform r ? r.Angle : to;
        if (Math.Abs(from - to) < 0.01) { SetValue(target, property, to); return; }
        var animation = new DoubleAnimation
        {
            From = from, To = to, Duration = new Duration(TimeSpan.FromMilliseconds(milliseconds)),
            EasingFunction = new CubicEase { EasingMode = EasingMode.EaseOut }, EnableDependentAnimation = true,
        };
        Storyboard.SetTarget(animation, target);
        Storyboard.SetTargetProperty(animation, property);
        var board = new Storyboard();
        board.Children.Add(animation);
        Action? unregister = null;
        void Finish()
        {
            if (!_running.Remove(target)) return;
            unregister?.Invoke();
            board.Stop();
            SetValue(target, property, to);
        }
        board.Completed += (_, _) => Finish();
        _running[target] = Finish;
        unregister = PrototypeSettings.Motion.RegisterDecoration(Finish);
        board.Begin();
    }

    private void Cancel(DependencyObject target)
    {
        if (_running.TryGetValue(target, out var finish)) finish();
    }

    private static void SetValue(DependencyObject target, string property, double value)
    {
        switch (target)
        {
            case TranslateTransform shift when property == "Y": shift.Y = value; break;
            case RotateTransform rotate when property == "Angle": rotate.Angle = value; break;
        }
    }

    // ---- keyboard ---------------------------------------------------------------------------------------------------------------

    private void OnPreviewKeyDown(object sender, KeyRoutedEventArgs e)
    {
        NavKey? key = e.Key switch
        {
            VirtualKey.Up => NavKey.Up, VirtualKey.Down => NavKey.Down, VirtualKey.Home => NavKey.Home, VirtualKey.End => NavKey.End,
            VirtualKey.Left => NavKey.Left, VirtualKey.Right => NavKey.Right, VirtualKey.Enter => NavKey.Enter, VirtualKey.Space => NavKey.Space,
            _ => null,
        };
        if (key is null) return;
        static bool Down(VirtualKey virtualKey) => InputKeyboardSource.GetKeyStateForCurrentThread(virtualKey).HasFlag(CoreVirtualKeyStates.Down);
        var modified = Down(VirtualKey.Control) || Down(VirtualKey.Menu) || Down(VirtualKey.LeftWindows) || Down(VirtualKey.RightWindows);
        var result = _model.HandleKey(key.Value, modified, autoRepeat: e.KeyStatus.WasKeyDown);
        if (!result.Handled) return;
        e.Handled = true;   // the focused button must not also "click" on Enter / Space
        Apply(result, focus: true);
    }
}
