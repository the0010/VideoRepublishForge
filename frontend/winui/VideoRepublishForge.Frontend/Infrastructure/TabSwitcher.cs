using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Connects a <see cref="SelectorBar"/> (the page's sub-navigation, which replaced Pivot) to the panels it switches between: exactly
/// one panel is visible. There is no slide transition, so nothing here needs a reduce-motion branch. Panels that are hidden stay in
/// the tree, so their input and scroll position survive a tab change.
/// </summary>
internal sealed class TabSwitcher
{
    private readonly SelectorBar _bar;
    private readonly IReadOnlyList<UIElement> _panels;
    private int _index = -1;
    private bool _applying;

    /// <summary>The bar must already contain one SelectorBarItem per panel (in the same order).</summary>
    public TabSwitcher(SelectorBar bar, IReadOnlyList<UIElement> panels)
    {
        _bar = bar;
        _panels = panels;
        _bar.SelectionChanged += (_, _) =>
        {
            if (!_applying) Apply(_bar.Items.IndexOf(_bar.SelectedItem));
        };
        var start = _bar.Items.IndexOf(_bar.SelectedItem);
        Apply(start >= 0 ? start : 0);
    }

    /// <summary>Raised after the visible panel changed (also when the code changes it).</summary>
    public event Action<int>? Changed;

    public SelectorBar Bar => _bar;

    public int SelectedIndex
    {
        get => _index;
        set => Apply(value);
    }

    private void Apply(int index)
    {
        if (index < 0 || index >= _panels.Count || index == _index) return;
        _applying = true;
        try
        {
            _index = index;
            for (var i = 0; i < _panels.Count; i++) _panels[i].Visibility = i == index ? Visibility.Visible : Visibility.Collapsed;
            if (index < _bar.Items.Count && !ReferenceEquals(_bar.SelectedItem, _bar.Items[index])) _bar.SelectedItem = _bar.Items[index];
        }
        finally { _applying = false; }
        Changed?.Invoke(index);
    }

    /// <summary>Header text of a tab, for example to append a count or an unsaved mark ("下载队列 (3)").</summary>
    public void SetHeader(int index, string text)
    {
        if (index >= 0 && index < _bar.Items.Count) _bar.Items[index].Text = text;
    }

    /// <summary>Builds a bar and a host grid from header / content pairs (for pages assembled in code).</summary>
    public static (SelectorBar Bar, Grid Host, TabSwitcher Switcher) Build(params (string Header, UIElement Content)[] tabs)
    {
        var bar = new SelectorBar();
        var host = new Grid();
        foreach (var (header, content) in tabs)
        {
            bar.Items.Add(new SelectorBarItem { Text = header });
            host.Children.Add(content);
        }
        var switcher = new TabSwitcher(bar, tabs.Select(tab => tab.Content).ToList());
        return (bar, host, switcher);
    }
}
