using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// Draws the <see cref="NoticeCenter"/>: every active notice is an InfoBar in a strip that sits above the page (the shell puts the control in a row over the page
/// frame; it takes no room while there is no notice). The page starts below the strip, so a notice that stays until it is closed never covers the page's buttons
/// or its status bar. Success and information disappear after 4 s, warnings after 8 s, errors stay until closed. <see cref="Post"/> may be called from any thread.
/// <see cref="ShowRecent"/> opens the list of the last notices next to a button of the shell, so a notice that went away can still be read.
/// Appearing and disappearing are immediate (nothing animates here), so there is nothing to finish for "reduce motion".
/// </summary>
public sealed partial class NoticeHost : UserControl
{
    private readonly Dictionary<string, InfoBar> _bars = new();
    private readonly DispatcherQueueTimer? _timer;
    private readonly DispatcherQueue _queue;

    public NoticeHost()
    {
        InitializeComponent();
        _queue = DispatcherQueue.GetForCurrentThread();
        Center = new NoticeCenter();
        Center.Changed += OnCenterChanged;
        _timer = _queue.CreateTimer();
        _timer.Interval = TimeSpan.FromMilliseconds(500);
        _timer.IsRepeating = true;
        _timer.Tick += (_, _) => Center.Tick(Environment.TickCount64);
    }

    public NoticeCenter Center { get; }

    /// <summary>How many notices the recent list holds (for a badge on the shell's button).</summary>
    public int RecentCount => Center.Recent.Count;

    /// <summary>Raised after the recent list changed.</summary>
    public event Action? RecentChanged;

    /// <summary>Shows a notice. A second call with the same <paramref name="id"/> updates the first one instead of stacking another.</summary>
    public void Post(string id, NoticeSeverity severity, string message, string? title = null, string? actionText = null, Action? action = null)
    {
        var item = new NoticeItem(id, severity, message, title, actionText, action);
        if (_queue.HasThreadAccess) Center.Post(item, Environment.TickCount64);
        else _queue.TryEnqueue(() => Center.Post(item, Environment.TickCount64));
    }

    public void Dismiss(string id)
    {
        if (_queue.HasThreadAccess) Center.Dismiss(id);
        else _queue.TryEnqueue(() => Center.Dismiss(id));
    }

    private void OnCenterChanged()
    {
        Reconcile();
        RecentChanged?.Invoke();
        var timed = Center.NextDueMs is not null;
        if (_timer is not null && timed != _timer.IsRunning)
        {
            if (timed) _timer.Start(); else _timer.Stop();
        }
    }

    private void Reconcile()
    {
        var active = Center.Active;
        // No notice, no strip: the page keeps its whole height.
        Margin = active.Count == 0 ? new Thickness(0) : new Thickness(24, 8, 24, 0);
        var keep = new HashSet<string>(active.Select(item => item.Id));
        foreach (var id in _bars.Keys.Where(id => !keep.Contains(id)).ToList())
        {
            Stack.Children.Remove(_bars[id]);
            _bars.Remove(id);
        }
        for (var i = 0; i < active.Count; i++)
        {
            var item = active[i];
            if (!_bars.TryGetValue(item.Id, out var bar))
            {
                bar = new InfoBar { IsOpen = true, IsClosable = true };
                var id = item.Id;
                bar.CloseButtonClick += (_, _) => Center.Dismiss(id);
                _bars[item.Id] = bar;
                Stack.Children.Insert(Math.Min(i, Stack.Children.Count), bar);
            }
            Fill(bar, item);
        }
    }

    private void Fill(InfoBar bar, NoticeItem item)
    {
        bar.Severity = item.Severity switch
        {
            NoticeSeverity.Success => InfoBarSeverity.Success,
            NoticeSeverity.Warning => InfoBarSeverity.Warning,
            NoticeSeverity.Error => InfoBarSeverity.Error,
            _ => InfoBarSeverity.Informational,
        };
        bar.Title = item.Title ?? string.Empty;
        bar.Message = item.Message;
        bar.IsOpen = true;
        if (item.Action is { } action && !string.IsNullOrEmpty(item.ActionText))
        {
            var id = item.Id;
            var button = new Button { Content = item.ActionText, HorizontalAlignment = HorizontalAlignment.Right };
            button.Click += (_, _) => { action(); Center.Dismiss(id); };
            bar.ActionButton = button;
        }
        else
        {
            bar.ActionButton = null;
        }
    }

    /// <summary>Opens the list of recent notices below <paramref name="anchor"/>.</summary>
    public void ShowRecent(FrameworkElement anchor)
    {
        var panel = new StackPanel { Spacing = 6, MinWidth = 300, MaxWidth = 420 };
        panel.Children.Add(new TextBlock { Text = "最近通知", Style = (Style)Application.Current.Resources["VrfSectionTitleStyle"] });
        var recent = Center.Recent;
        if (recent.Count == 0)
        {
            panel.Children.Add(new TextBlock { Text = "没有通知。", Style = (Style)Application.Current.Resources["VrfMutedTextStyle"] });
        }
        foreach (var item in recent)
        {
            var line = new StackPanel { Spacing = 2 };
            var kind = item.Severity switch { NoticeSeverity.Error => "失败", NoticeSeverity.Warning => "注意", NoticeSeverity.Success => "完成", _ => string.Empty };
            var heading = string.Join(" · ", new[] { kind, item.Title ?? string.Empty }.Where(part => part.Length > 0));
            if (heading.Length > 0)
                line.Children.Add(new TextBlock { Text = heading, Style = (Style)Application.Current.Resources["VrfSubsectionTitleStyle"] });
            line.Children.Add(new TextBlock { Text = item.Message, Style = (Style)Application.Current.Resources["VrfBodyTextStyle"], IsTextSelectionEnabled = true });
            panel.Children.Add(line);
        }
        if (recent.Count > 0)
        {
            var clear = new Button { Content = "清空列表", HorizontalAlignment = HorizontalAlignment.Right };
            clear.Click += (_, _) => Center.ClearRecent();
            panel.Children.Add(clear);
        }
        var flyout = new Flyout { Content = new ScrollViewer { Content = panel, MaxHeight = 360, VerticalScrollBarVisibility = ScrollBarVisibility.Auto } };
        flyout.ShowAt(anchor);
    }
}
