using System.Collections.Specialized;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using VideoRepublishForge.Frontend.Infrastructure;
using Windows.ApplicationModel.DataTransfer;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// The log drawer. The page appends text with <see cref="Append"/> (several lines at once are fine; incremental, no rebuild) and
/// the viewer keeps at most <see cref="LogBuffer.Capacity"/> lines. <see cref="IsExpanded"/> opens / closes the list (a transition,
/// immediate under "reduce motion"). Following the end stops when the user scrolls up and resumes at the end ("回到末尾").
/// </summary>
public sealed partial class LogViewer : UserControl
{
    public static readonly DependencyProperty TitleProperty = DependencyProperty.Register(
        nameof(Title), typeof(string), typeof(LogViewer), new PropertyMetadata("日志", (d, _) => ((LogViewer)d).ApplyHeader()));

    private ScrollViewer? _scroll;
    private bool _follow = true;
    private bool _scrollQueued;
    private bool _expanded;

    public static readonly DependencyProperty ExtraProperty = DependencyProperty.Register(
        nameof(Extra), typeof(UIElement), typeof(LogViewer), new PropertyMetadata(null, (d, e) =>
        {
            var viewer = (LogViewer)d;
            viewer.ExtraHost.Content = e.NewValue;
            viewer.ExtraHost.Visibility = e.NewValue is null ? Visibility.Collapsed : Visibility.Visible;
        }));

    public LogViewer() : this(new LogBuffer()) { }

    public LogViewer(LogBuffer buffer)
    {
        Buffer = buffer;
        InitializeComponent();
        List.ItemsSource = Buffer.Items;
        Buffer.Items.CollectionChanged += OnItemsChanged;
        Unloaded += (_, _) => Buffer.Items.CollectionChanged -= OnItemsChanged;
        Loaded += (_, _) => { Buffer.Items.CollectionChanged -= OnItemsChanged; Buffer.Items.CollectionChanged += OnItemsChanged; ApplyHeader(); };
        ApplyHeader();
    }

    public LogBuffer Buffer { get; }

    public string Title { get => (string)GetValue(TitleProperty); set => SetValue(TitleProperty, value); }

    /// <summary>An element in the header (for example a choice of what the log shows), between the title and the buttons.</summary>
    public UIElement? Extra { get => (UIElement?)GetValue(ExtraProperty); set => SetValue(ExtraProperty, value); }

    /// <summary>Raised after the user cleared the log with its "清除" button, so a page can clear the log it keeps itself too.</summary>
    public event Action? Cleared;

    public bool IsExpanded
    {
        get => _expanded;
        set => SetExpanded(value, animate: true);
    }

    /// <summary>True while new lines scroll the list to its end.</summary>
    public bool IsFollowing => _follow;

    public void Append(string text) => Buffer.Append(text);
    public void Clear() => Buffer.Clear();

    private void SetExpanded(bool expanded, bool animate)
    {
        if (_expanded == expanded) return;
        _expanded = expanded;
        IconBinding.SetName(ChevronIcon, expanded ? "ChevronDown" : "ChevronRight");
        AnimatedVisibility.SetShown(List, expanded, animate);
        if (expanded) { _follow = true; QueueScrollToEnd(); }
        ApplyHeader();
    }

    private void ApplyHeader()
    {
        TitleText.Text = Buffer.Count == 0 ? Title : $"{Title}（{Buffer.Count}）";
        TailButton.Visibility = _expanded && !_follow ? Visibility.Visible : Visibility.Collapsed;
        CopyButton.IsEnabled = ClearButton.IsEnabled = Buffer.Count > 0;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(ToggleButton, _expanded ? $"{Title}：已展开，点击收起" : $"{Title}：已收起，点击展开");
    }

    private void OnItemsChanged(object? sender, NotifyCollectionChangedEventArgs e)
    {
        ApplyHeader();
        if (_expanded && _follow) QueueScrollToEnd();
    }

    private void QueueScrollToEnd()
    {
        if (_scrollQueued) return;
        _scrollQueued = true;
        // One scroll per burst of lines, after the list has laid out the new items.
        DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, () =>
        {
            _scrollQueued = false;
            if (!_expanded || Buffer.Count == 0) return;
            EnsureScroll();
            List.ScrollIntoView(Buffer.Items[^1]);
        });
    }

    private void EnsureScroll()
    {
        if (_scroll is not null) return;
        _scroll = FindScrollViewer(List);
        if (_scroll is not null) _scroll.ViewChanged += OnViewChanged;
    }

    private void OnViewChanged(object? sender, ScrollViewerViewChangedEventArgs e)
    {
        if (_scroll is null || e.IsIntermediate) return;
        var follow = LogBuffer.IsAtTail(_scroll.VerticalOffset, _scroll.ViewportHeight, _scroll.ExtentHeight);
        if (follow == _follow) return;
        _follow = follow;
        ApplyHeader();
    }

    private static ScrollViewer? FindScrollViewer(DependencyObject root)
    {
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(root); i++)
        {
            var child = VisualTreeHelper.GetChild(root, i);
            if (child is ScrollViewer viewer) return viewer;
            if (FindScrollViewer(child) is { } nested) return nested;
        }
        return null;
    }

    private void OnToggleClick(object sender, RoutedEventArgs e) => SetExpanded(!_expanded, animate: true);

    private void OnTailClick(object sender, RoutedEventArgs e)
    {
        _follow = true;
        ApplyHeader();
        QueueScrollToEnd();
    }

    private void OnCopyClick(object sender, RoutedEventArgs e)
    {
        var package = new DataPackage();
        package.SetText(Buffer.ToText());
        Clipboard.SetContent(package);
    }

    private void OnClearClick(object sender, RoutedEventArgs e)
    {
        Buffer.Clear();
        _follow = true;
        ApplyHeader();
        Cleared?.Invoke();
    }
}
