namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>The keys the settings navigation answers (arrow keys, Home / End, Enter / Space).</summary>
public enum NavKey { Up, Down, Home, End, Left, Right, Enter, Space }

/// <summary>One row of the two-level list: a category header (level 1) or a route (level 2).</summary>
public sealed class NavRow
{
    internal NavRow(NavGroup group, string key, string title, bool isHeader, bool enabled)
    {
        Group = group;
        Key = key;
        Title = title;
        IsHeader = isHeader;
        Enabled = enabled;
    }

    public NavGroup Group { get; }

    /// <summary>The route key; for a header it is the category title.</summary>
    public string Key { get; }

    public string Title { get; }
    public bool IsHeader { get; }
    public bool Enabled { get; set; }
}

/// <summary>A collapsible category with its routes.</summary>
public sealed class NavGroup
{
    internal NavGroup(string title, bool expanded)
    {
        Title = title;
        Expanded = expanded;
        Header = new NavRow(this, title, title, isHeader: true, enabled: true);
    }

    public string Title { get; }
    public bool Expanded { get; internal set; }
    public NavRow Header { get; }
    public List<NavRow> Routes { get; } = new();
}

/// <summary>The rows a scroll must keep in view: from <see cref="First"/> to <see cref="Last"/> (often the same row).</summary>
public readonly record struct NavReveal(NavRow First, NavRow Last);

/// <summary>
/// What a navigation step changed, so the control can animate it: whether the key was used, the route that became current (null = unchanged),
/// the categories that opened or closed, the row that now has the keyboard focus ring and the rows to scroll into view.
/// </summary>
public sealed class NavResult
{
    public bool Handled { get; internal set; }
    public string? SelectedRoute { get; internal set; }
    public List<NavGroup> ExpandChanged { get; } = new();
    public NavRow? FocusRow { get; internal set; }
    public NavReveal? Reveal { get; internal set; }
    public bool Changed => SelectedRoute is not null || ExpandChanged.Count > 0 || Reveal is not null || FocusRow is not null;
}

/// <summary>
/// The state machine of the settings navigation, without any WinUI type (the tests project links this file). It mirrors the Qt widget
/// <c>gui/components/settings_navigation.py</c> and docs/ui-design-guide.md ("two-level navigation"):
/// the level-1 categories collapse; Up / Down walk the visible rows (a category header, and its routes while it is open); Left closes an open
/// header or moves from a route to its header; Right opens a closed header or enters the first route; Enter / Space toggle a header; Home / End jump
/// to the first and last visible row; moving the focus onto a route selects it; selecting a route opens its category; closing the category that holds the
/// focus moves the focus to its header; keys with Ctrl / Alt / Meta belong to the page (Ctrl+PageUp / PageDown call <see cref="MoveRoute"/>).
/// The geometry (row heights, spacing) lives here too, so the selection indicator and the scroll target are the same numbers in tests and on screen.
/// </summary>
public sealed class SettingsNavModel
{
    public const double HeaderHeight = 38;
    public const double RowHeight = 32;
    public const double GroupSpacing = 2;
    public const double ContentPad = 4;

    /// <summary>A route among the first few of its category brings the category header into view with it.</summary>
    public const int HeadingRevealRoutes = 3;

    private readonly List<NavGroup> _groups = new();
    private readonly Dictionary<string, NavRow> _routes = new(StringComparer.Ordinal);
    private NavRow? _current;
    private NavRow? _focus;

    public IReadOnlyList<NavGroup> Groups => _groups;

    public NavGroup AddGroup(string title, bool expanded = true)
    {
        if (_groups.Any(group => group.Title == title)) throw new ArgumentException($"Category '{title}' exists.", nameof(title));
        var group = new NavGroup(title, expanded);
        _groups.Add(group);
        return group;
    }

    public NavRow AddRoute(string key, string title, bool enabled = true)
    {
        if (_groups.Count == 0) throw new InvalidOperationException("Add a category first.");
        if (_routes.ContainsKey(key)) throw new ArgumentException($"Route '{key}' exists.", nameof(key));
        var group = _groups[^1];
        var row = new NavRow(group, key, title, isHeader: false, enabled);
        group.Routes.Add(row);
        _routes[key] = row;
        return row;
    }

    public IReadOnlyCollection<string> RouteKeys => _routes.Keys;
    public IEnumerable<NavRow> AllRoutes => _groups.SelectMany(group => group.Routes);
    public NavRow? CurrentRow => _current;
    public string? CurrentRoute => _current?.Key;
    public NavRow? Route(string key) => _routes.TryGetValue(key, out var row) ? row : null;
    public NavGroup? Group(string title) => _groups.FirstOrDefault(group => group.Title == title);
    public bool IsExpanded(string title) => Group(title)?.Expanded ?? false;

    // ---- focus ----------------------------------------------------------------------------------------------------------------

    /// <summary>The row that shows the focus ring: the keyboard focus, else the current route, else the first header; a route in a closed category is shown at its header.</summary>
    public NavRow? EffectiveFocusRow()
    {
        var row = _focus ?? _current;
        if (row is null && _groups.Count > 0) row = _groups[0].Header;
        if (row is not null && !row.IsHeader && !row.Group.Expanded) row = row.Group.Header;
        return row;
    }

    /// <summary>The route key of the focus row, or the category title when a header has the focus (the Qt <c>focus_target</c>).</summary>
    public string? FocusTarget => EffectiveFocusRow()?.Key;

    /// <summary>The visible rows in order: every header, and the enabled routes of the open categories.</summary>
    public List<NavRow> NavigableRows()
    {
        var rows = new List<NavRow>();
        foreach (var group in _groups)
        {
            rows.Add(group.Header);
            if (group.Expanded) rows.AddRange(group.Routes.Where(route => route.Enabled));
        }
        return rows;
    }

    // ---- commands -------------------------------------------------------------------------------------------------------------

    /// <summary>Makes <paramref name="key"/> the current route (its category opens). An unknown key does nothing.</summary>
    public NavResult SelectRoute(string key)
    {
        var result = new NavResult();
        if (!_routes.TryGetValue(key, out var row)) return result;
        result.Handled = true;
        if (!ReferenceEquals(row, _current)) result.SelectedRoute = key;
        _current = row;
        _focus = row;
        result.FocusRow = row;
        if (!row.Group.Expanded)
        {
            row.Group.Expanded = true;
            result.ExpandChanged.Add(row.Group);
        }
        result.Reveal = RevealRowsOf(row);
        return result;
    }

    /// <summary>Opens or closes a category. Closing the one that holds the focus moves the focus to its header.</summary>
    public NavResult SetExpanded(string title, bool expanded, bool reveal)
    {
        var result = new NavResult();
        var group = Group(title);
        if (group is null) return result;
        result.Handled = true;
        ApplyExpanded(group, expanded, reveal, result);
        return result;
    }

    public NavResult Toggle(string title)
    {
        var group = Group(title);
        return group is null ? new NavResult() : SetExpanded(title, !group.Expanded, reveal: true);
    }

    /// <summary>Selects the route <paramref name="step"/> places after (or before) the current one, across categories (Ctrl+PageDown / PageUp). False at both ends.</summary>
    public NavResult MoveRoute(int step)
    {
        var routes = AllRoutes.ToList();
        if (_current is null) return new NavResult();
        var index = routes.IndexOf(_current) + step;
        if (index < 0 || index >= routes.Count || routes[index] == _current) return new NavResult();
        return SelectRoute(routes[index].Key);
    }

    /// <summary>Handles one key press (see the class summary). <paramref name="modified"/> is true when Ctrl, Alt or Meta is held: the page owns those.</summary>
    public NavResult HandleKey(NavKey key, bool modified = false, bool autoRepeat = false)
    {
        var result = new NavResult();
        if (modified) return result;
        var rows = NavigableRows();
        var row = EffectiveFocusRow();
        if (rows.Count == 0 || row is null) return result;
        if (!rows.Contains(row)) row = row.Group.Header;
        var index = rows.IndexOf(row);
        switch (key)
        {
            case NavKey.Down:
            case NavKey.Up:
                MoveFocus(rows[Math.Clamp(index + (key == NavKey.Down ? 1 : -1), 0, rows.Count - 1)], result);
                break;
            case NavKey.Home: MoveFocus(rows[0], result); break;
            case NavKey.End: MoveFocus(rows[^1], result); break;
            case NavKey.Left:
                if (row.IsHeader)
                {
                    if (row.Group.Expanded) ApplyExpanded(row.Group, false, reveal: false, result);
                }
                else MoveFocus(row.Group.Header, result);
                break;
            case NavKey.Right:
                if (row.IsHeader)
                {
                    if (!row.Group.Expanded) ApplyExpanded(row.Group, true, reveal: true, result);
                    else if (row.Group.Routes.FirstOrDefault(route => route.Enabled) is { } first) MoveFocus(first, result);
                }
                break;
            case NavKey.Enter:
            case NavKey.Space:
                if (row.IsHeader && !autoRepeat) ApplyExpanded(row.Group, !row.Group.Expanded, reveal: true, result);
                break;
        }
        result.Handled = true;
        return result;
    }

    /// <summary>A click on a row: a header toggles its category (and takes the focus ring), a route is selected.</summary>
    public NavResult Click(NavRow row)
    {
        if (!row.IsHeader) return SelectRoute(row.Key);
        _focus = row;
        var result = Toggle(row.Group.Title);
        result.FocusRow = row;
        return result;
    }

    private void MoveFocus(NavRow row, NavResult result)
    {
        if (row.IsHeader)
        {
            _focus = row;
            result.FocusRow = row;
            result.Reveal = new NavReveal(row, row);
            return;
        }
        var selected = SelectRoute(row.Key);
        result.SelectedRoute = selected.SelectedRoute;
        result.FocusRow = selected.FocusRow;
        result.Reveal = selected.Reveal;
        result.ExpandChanged.AddRange(selected.ExpandChanged);
    }

    private void ApplyExpanded(NavGroup group, bool expanded, bool reveal, NavResult result)
    {
        if (group.Expanded == expanded) return;
        group.Expanded = expanded;
        result.ExpandChanged.Add(group);
        if (!expanded && _focus is not null && ReferenceEquals(_focus.Group, group))
        {
            _focus = group.Header;
            result.FocusRow = group.Header;
        }
        if (reveal && expanded && group.Routes.Count > 0) result.Reveal = new NavReveal(group.Header, group.Routes[^1]);
    }

    private static NavReveal RevealRowsOf(NavRow row)
    {
        if (row.IsHeader) return new NavReveal(row, row);
        // Near the start of a category the header comes along when it fits.
        return row.Group.Routes.IndexOf(row) < HeadingRevealRoutes ? new NavReveal(row.Group.Header, row) : new NavReveal(row, row);
    }

    // ---- geometry (final sizes, once every open / close has finished) ------------------------------------------------------------

    /// <summary>Height of a category with all of its routes (open) or just its header (closed).</summary>
    public static double GroupHeight(NavGroup group) =>
        HeaderHeight + (group.Expanded ? group.Routes.Count * RowHeight : 0);

    /// <summary>(top, bottom) of <paramref name="row"/> in the list once every open / close is done. A route of a closed category has no extent: it sits at the header.</summary>
    public (double Top, double Bottom) Extent(NavRow row)
    {
        var y = ContentPad;
        foreach (var group in _groups)
        {
            if (ReferenceEquals(group, row.Group))
            {
                if (row.IsHeader || !group.Expanded) return (y, y + HeaderHeight);
                var top = y + HeaderHeight + group.Routes.IndexOf(row) * RowHeight;
                return (top, top + RowHeight);
            }
            y += GroupHeight(group) + GroupSpacing;
        }
        return (y, y);
    }

    public double ContentHeight => ContentPad * 2 + _groups.Sum(GroupHeight) + GroupSpacing * Math.Max(0, _groups.Count - 1);

    /// <summary>
    /// Where to scroll so <paramref name="reveal"/> is visible: null when it already is. A span taller than the view keeps its LAST row; reaching
    /// the first or last row of the list scrolls to the very start or end. <paramref name="position"/> is the scroll offset the view is moving to.
    /// </summary>
    public double? ScrollTarget(NavReveal reveal, double viewport, double position)
    {
        var top = Extent(reveal.First).Top;
        var bottom = Extent(reveal.Last).Bottom;
        if (bottom - top > viewport) top = Extent(reveal.Last).Top;
        var content = ContentHeight;
        double wanted;
        if (top < position) wanted = top <= ContentPad ? 0 : top;
        else if (bottom > position + viewport) wanted = bottom >= content - ContentPad ? content - viewport : bottom - viewport;
        else return null;
        return Math.Max(0, Math.Min(wanted, Math.Max(0, content - viewport)));
    }
}
