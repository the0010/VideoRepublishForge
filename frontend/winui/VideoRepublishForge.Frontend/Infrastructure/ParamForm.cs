using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// A form generated from the host's parameter table (<c>advanced_spec</c> of <c>speech.get_params</c>).
/// The host owns the keys, ranges, defaults and validation; this class only turns each entry into a
/// control, shows the saved value and reports the entries the user actually changed. It never decides
/// what is valid and never saves anything by itself.
/// Rows look like the Qt page's: the label with a colon at the left, the control at the right (a check box takes the control column with its text), the explanation as the
/// tool tip - or, where Qt shows one under the row, as a line under it (<see cref="ParamQtText"/> holds the Qt words; the table's own label and hint are the fallback).
/// What the table says about the entry's surroundings is applied here as it is typed, before the host's check on save:
/// <c>depends_on</c> disables an entry whose condition does not hold (a VAD value while VAD is off), <c>max_ref</c> lowers its upper limit to
/// another entry's value, <c>zero_label</c> explains the number. A table without those fields behaves as before: everything
/// enabled, the declared range. A rejected value is marked at its own field (<see cref="ShowError"/>), whichever group it is in.
/// An entry can also be shown a second time (<see cref="CreateMirror"/>): Qt shows the Qwen segmenting values in two places that always show the same value.
/// </summary>
internal sealed class ParamForm
{
    private const double LabelWidth = 190;

    private sealed class Entry
    {
        public required string Key { get; init; }
        public required string Kind { get; init; }
        public required string Label { get; init; }
        public required FrameworkElement Control { get; init; }
        public required ContentControl Row { get; init; }
        public required TextBlock Note { get; init; }
        public required TextBlock Error { get; init; }
        public required int Decimals { get; init; }
        public required double Minimum { get; init; }
        public required double Maximum { get; init; }
        public required string[] Extensions { get; init; }
        public required IReadOnlyList<ParamCondition> Conditions { get; init; }
        public required string MaxRef { get; init; }
        public required string ZeroLabel { get; init; }
        public required int Group { get; init; }
        /// <summary>For an entry the page placed elsewhere than its group: the group name the page routes it by.</summary>
        public string Home { get; set; } = string.Empty;
        public List<Mirror> Mirrors { get; } = new();
    }

    /// <summary>A second editor of an entry (the Qt "长音视频定位" rows): it follows the entry and writes through it.</summary>
    private sealed class Mirror
    {
        public NumberBox? Number;
        public TextBlock? Note;
        public TextBox? Text;
        /// <summary>The editor in a control, because only a Control can be disabled as a unit.</summary>
        public ContentControl Root = null!;
    }

    private readonly Dictionary<string, Entry> _entries = new();

    /// <summary>One group of the table as shown: a section (<see cref="SettingLayout.FormSection"/>) with the title above one card, folded at the start when the page says so.</summary>
    private readonly List<(StackPanel? Section, string Name)> _groups = new();
    private JsonElement _baseline;
    private bool _loading;
    private bool _enabled = true;
    private bool _mirrorSync;
    private Entry? _errorAt;

    public bool IsBuilt => _entries.Count > 0;
    public IEnumerable<string> Keys => _entries.Keys;
    public bool Has(string key) => _entries.ContainsKey(key);

    /// <summary>The name of the group (section) an entry is in, or null for a key the form does not have.</summary>
    public string? GroupName(string key) =>
        _entries.TryGetValue(key, out var entry) ? entry.Group >= 0 && entry.Group < _groups.Count ? _groups[entry.Group].Name : entry.Home : null;

    /// <summary>
    /// The current text of a basic parameter the form does not hold itself (for example <c>vad_enabled</c>, <c>whisper_output_format</c>), or null
    /// when unknown. Entries that depend on one are re-evaluated by <see cref="Refresh"/>, which the page calls when that parameter changes.
    /// </summary>
    public Func<string, string?>? External { get; set; }

    /// <summary>Raised when the user changes any entry (not while values are loaded): the page writes the change after a moment.</summary>
    public event Action? Edited;

    /// <summary>
    /// Creates one section per group; <paramref name="hostFor"/> picks the panel a group lives in. <paramref name="relocate"/> may send single entries
    /// to a panel of their own (the page lays those out itself: Qt has them in another card); <paramref name="bare"/> names groups whose entries go
    /// straight into their panel without a title or card; <paramref name="collapsed"/> names groups that start folded (Qt: "Qwen 分段与高级参数");
    /// <paramref name="inline"/> names the entries that sit in one line with their neighbours (Qt: "最小时长: [ ] ms"): the text before and after the control.
    /// </summary>
    public void Build(JsonElement specs, Func<string, Panel> hostFor, Func<string[], Task<string?>> pickFile, Func<Task<string?>> pickFolder,
        Func<string, Panel?>? relocate = null, ISet<string>? bare = null, ISet<string>? collapsed = null,
        IReadOnlyDictionary<string, (string Lead, string Trail)>? inline = null)
    {
        if (IsBuilt) return;
        _pickFolder = pickFolder;
        var groups = new List<(string Name, StackPanel Body)>();
        foreach (var spec in specs.ValueKind == JsonValueKind.Array ? specs.EnumerateArray().ToList() : new List<JsonElement>())
        {
            var key = spec.Str("key");
            var group = spec.Str("group");
            if (relocate?.Invoke(key) is { } target)
            {
                // an entry the page lays out itself sits in a row whose label the page writes: no label column of its own
                var moved = CreateEntry(spec, -1, pickFile, pickFolder, inline?.TryGetValue(key, out var line) == true ? line : (string.Empty, string.Empty));
                moved.Home = group;
                _entries[moved.Key] = moved;
                target.Children.Add(moved.Row);
                continue;
            }
            var index = groups.FindIndex(item => item.Name == group);
            if (index < 0)
            {
                groups.Add((group, new StackPanel { Spacing = 12, Padding = new Thickness(0, 10, 0, 10) }));
                index = groups.Count - 1;
            }
            var entry = CreateEntry(spec, index, pickFile, pickFolder, null);
            _entries[entry.Key] = entry;
            groups[index].Body.Children.Add(entry.Row);
        }
        foreach (var (name, body) in groups)
        {
            StackPanel? section = null;
            if (bare?.Contains(name) == true) hostFor(name).Children.Add(body);
            else
            {
                var folded = collapsed?.Contains(name) == true;
                section = SettingLayout.FormSection(name, new FrameworkElement[] { body }, showTitle: true, collapsible: folded, expanded: !folded);
                hostFor(name).Children.Add(section);
            }
            _groups.Add((section, name));
        }
        Refresh();
    }

    private static IReadOnlyList<ParamCondition> ReadConditions(JsonElement spec)
    {
        var conditions = new List<ParamCondition>();
        foreach (var item in spec.Items("depends_on"))
        {
            var key = item.Str("key");
            if (key.Length == 0 || !item.TryGet("equals", out var expected)) continue;
            conditions.Add(new ParamCondition(key, expected.ValueKind switch
            {
                JsonValueKind.True => ParamRules.Text(true),
                JsonValueKind.False => ParamRules.Text(false),
                JsonValueKind.String => expected.GetString() ?? string.Empty,
                _ => expected.ToString(),
            }));
        }
        return conditions;
    }

    private static TextBlock Caption(string text) =>
        new() { Text = text, VerticalAlignment = VerticalAlignment.Center, Style = (Style)Application.Current.Resources["VrfBodyTextStyle"] };

    private Entry CreateEntry(JsonElement spec, int group, Func<string[], Task<string?>> pickFile, Func<Task<string?>> pickFolder, (string Lead, string Trail)? inline)
    {
        var key = spec.Str("key");
        var kind = spec.Str("kind");
        var qt = ParamQtText.Find(key);
        var label = qt?.Label ?? spec.Str("label");
        var hint = qt?.Hint;
        var tip = qt?.Tip ?? spec.Str("hint");
        var decimals = (int)spec.Int("decimals");
        var minimum = spec.Num("min");
        var maximum = spec.Num("max");
        var extensions = spec.Strings("extensions").ToArray();
        var note = new TextBlock { Style = (Style)Application.Current.Resources["VrfMutedTextStyle"], Visibility = Visibility.Collapsed, VerticalAlignment = VerticalAlignment.Center };
        var error = new TextBlock { Style = (Style)Application.Current.Resources["VrfDangerTextStyle"], Visibility = Visibility.Collapsed, TextWrapping = TextWrapping.Wrap };
        FrameworkElement control;
        // The control, with what sits beside it in the control column (a pick button, the zero note).
        FrameworkElement editor;
        switch (kind)
        {
            case "bool":
                {
                    // A check box with the label as its text (Qt's checkbox rows); it sits in the control column.
                    var check = new CheckBox { Content = qt?.Label ?? label, MinWidth = 0, HorizontalAlignment = HorizontalAlignment.Left };
                    check.Checked += (_, _) => Changed(key);
                    check.Unchecked += (_, _) => Changed(key);
                    control = editor = check;
                    break;
                }
            case "int":
            case "float":
                {
                    var box = new NumberBox
                    {
                        Minimum = minimum, Maximum = maximum,
                        SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Inline,
                        SmallChange = kind == "int" ? 1 : Math.Pow(10, -Math.Max(1, decimals)),
                        LargeChange = kind == "int" ? 10 : Math.Pow(10, -Math.Max(1, decimals) + 1),
                        ValidationMode = NumberBoxValidationMode.InvalidInputOverwritten,
                        HorizontalAlignment = HorizontalAlignment.Left, Width = 160,
                    };
                    box.ValueChanged += (_, _) => Changed(key);
                    var side = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
                    side.Children.Add(box);
                    side.Children.Add(note);
                    control = box;
                    editor = side;
                    AutomationProperties.SetName(box, label.TrimEnd(':'));
                    break;
                }
            case "path_file":
            case "path_dir":
                {
                    var box = new TextBox { HorizontalAlignment = HorizontalAlignment.Stretch, PlaceholderText = qt?.Placeholder ?? string.Empty, IsReadOnly = qt?.ReadOnly == true };
                    box.TextChanged += (_, _) => Changed(key);
                    var pick = new Button { Content = qt?.Pick ?? "选择…", VerticalAlignment = VerticalAlignment.Center };
                    pick.Click += async (_, _) =>
                    {
                        try
                        {
                            var chosen = kind == "path_file" ? await pickFile(extensions) : await pickFolder();
                            if (chosen is not null) box.Text = chosen;
                        }
                        catch (Exception) { /* the picker is a convenience; typing a path still works */ }
                    };
                    var line = new Grid { ColumnSpacing = 8 };
                    line.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
                    line.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
                    line.Children.Add(box);
                    Grid.SetColumn(pick, 1);
                    line.Children.Add(pick);
                    control = box;
                    editor = line;
                    AutomationProperties.SetName(box, label.TrimEnd(':'));
                    break;
                }
            default:
                {
                    var box = new TextBox { HorizontalAlignment = HorizontalAlignment.Stretch, PlaceholderText = qt?.Placeholder ?? string.Empty };
                    box.TextChanged += (_, _) => Changed(key);
                    if (spec.Bool("multiline"))
                    {
                        box.AcceptsReturn = true;
                        box.TextWrapping = TextWrapping.Wrap;
                        box.MinHeight = 64;
                        box.MaxHeight = 160;
                    }
                    control = editor = box;
                    AutomationProperties.SetName(box, label.TrimEnd(':'));
                    break;
                }
        }
        if (kind == "bool") AutomationProperties.SetName(control, label.TrimEnd(':'));
        if (tip.Length > 0) ToolTipService.SetToolTip(control, tip);

        FrameworkElement row;
        if (inline is { } words)
        {
            if (kind.StartsWith("path_"))
            {
                var stack = new StackPanel { Spacing = 3 };
                stack.Children.Add(editor);
                stack.Children.Add(error);
                row = stack;
            }
            else
            {
                // One line with its neighbours: [lead] control [trail] (the error follows when there is one).
                var line = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8, VerticalAlignment = VerticalAlignment.Center };
                if (words.Lead.Length > 0 && kind != "bool") line.Children.Add(Caption(words.Lead));
                line.Children.Add(editor);
                if (words.Trail.Length > 0) line.Children.Add(Caption(words.Trail));
                line.Children.Add(error);
                row = line;
            }
        }
        else
        {
            var grid = new Grid { RowSpacing = 3, ColumnSpacing = 16 };
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(LabelWidth) });
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            if (kind != "bool")
            {
                var caption = Caption(label.EndsWith(':') ? label : label + ":");
                caption.TextWrapping = TextWrapping.Wrap;
                grid.Children.Add(caption);
            }
            Grid.SetColumn(editor, 1);
            grid.Children.Add(editor);
            if (hint is { Length: > 0 })
            {
                var help = new TextBlock { Text = hint, Style = (Style)Application.Current.Resources["VrfMutedTextStyle"], TextWrapping = TextWrapping.Wrap };
                Grid.SetRow(help, 1);
                Grid.SetColumn(help, 1);
                grid.Children.Add(help);
            }
            Grid.SetRow(error, 2);
            Grid.SetColumn(error, 1);
            grid.Children.Add(error);
            row = grid;
        }
        return new Entry
        {
            Key = key, Kind = kind, Label = label, Control = control, Note = note,
            // a ContentControl, because only a Control can be disabled (and a disabled Control disables everything inside it)
            Row = new ContentControl { Content = row, IsTabStop = false, HorizontalContentAlignment = HorizontalAlignment.Stretch }, Error = error, Decimals = decimals,
            Minimum = minimum, Maximum = maximum, Extensions = extensions, Conditions = ReadConditions(spec), MaxRef = spec.Str("max_ref"),
            ZeroLabel = spec.Str("zero_label"), Group = group,
        };
    }

    private static TextBox TextOf(Entry entry) => (TextBox)entry.Control;

    private void Changed(string key)
    {
        if (_loading) return;
        if (_entries.TryGetValue(key, out var entry) && ReferenceEquals(_errorAt, entry)) ClearErrors();
        Refresh();
        if (!_mirrorSync) Edited?.Invoke();
    }

    private string? ValueText(string key)
    {
        if (_entries.TryGetValue(key, out var entry))
        {
            return entry.Kind switch
            {
                "bool" => ParamRules.Text(((CheckBox)entry.Control).IsChecked == true),
                "int" or "float" => double.IsNaN(((NumberBox)entry.Control).Value) ? null : ((NumberBox)entry.Control).Value.ToString(System.Globalization.CultureInfo.InvariantCulture),
                _ => TextOf(entry).Text,
            };
        }
        return External?.Invoke(key);
    }

    /// <summary>Re-evaluates what depends on other values: enabled state, upper limits and zero notes. Cheap; called after every edit.</summary>
    public void Refresh()
    {
        var wasLoading = _loading;
        _loading = true;   // limits and clamping below are not user edits
        try
        {
            foreach (var entry in _entries.Values)
            {
                entry.Row.IsEnabled = _enabled && ParamRules.Holds(entry.Conditions, ValueText);
                if (entry.Control is NumberBox box)
                {
                    if (entry.MaxRef.Length > 0 && _entries.TryGetValue(entry.MaxRef, out var reference) && reference.Control is NumberBox other)
                    {
                        var limit = ParamRules.EffectiveMax(entry.Maximum, double.IsNaN(other.Value) ? null : other.Value);
                        if (box.Maximum != limit) box.Maximum = limit;
                        if (!double.IsNaN(box.Value) && box.Value > limit) box.Value = limit;
                    }
                    var zero = ParamRules.ZeroNote(box.Value, entry.ZeroLabel);
                    entry.Note.Text = zero;
                    entry.Note.Visibility = zero.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
                }
                SyncMirrors(entry);
            }
        }
        finally { _loading = wasLoading; }
    }

    // ---- the second editor of an entry (Qt's mirrored rows) ------------------------------------------------------------------------------

    /// <summary>
    /// A second editor of <paramref name="key"/>: a number box or a read-only path box with its pick button. It always shows the entry's value, limits and zero note,
    /// and what is entered in it is written to the entry (so the page saves it like any other edit). Null for a key the form does not have.
    /// </summary>
    public FrameworkElement? CreateMirror(string key)
    {
        if (!_entries.TryGetValue(key, out var entry)) return null;
        var mirror = new Mirror();
        var qt = ParamQtText.Find(key);
        switch (entry.Kind)
        {
            case "int":
            case "float":
                {
                    var box = new NumberBox
                    {
                        Minimum = entry.Minimum, Maximum = entry.Maximum, SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Inline,
                        SmallChange = ((NumberBox)entry.Control).SmallChange, LargeChange = ((NumberBox)entry.Control).LargeChange,
                        ValidationMode = NumberBoxValidationMode.InvalidInputOverwritten, HorizontalAlignment = HorizontalAlignment.Left, Width = 160,
                    };
                    var note = new TextBlock { Style = (Style)Application.Current.Resources["VrfMutedTextStyle"], VerticalAlignment = VerticalAlignment.Center, Visibility = Visibility.Collapsed };
                    box.ValueChanged += (_, _) =>
                    {
                        if (_mirrorSync || double.IsNaN(box.Value) || entry.Control is not NumberBox primary || primary.Value == box.Value) return;
                        _mirrorSync = true;
                        try { primary.Value = box.Value; }
                        finally { _mirrorSync = false; }
                        if (!_loading) Edited?.Invoke();
                    };
                    AutomationProperties.SetName(box, (qt?.Label ?? entry.Label).TrimEnd(':'));
                    var side = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
                    side.Children.Add(box);
                    side.Children.Add(note);
                    mirror.Number = box;
                    mirror.Note = note;
                    mirror.Root = Hold(side);
                    break;
                }
            default:
                {
                    var box = new TextBox { HorizontalAlignment = HorizontalAlignment.Stretch, IsReadOnly = qt?.ReadOnly == true, PlaceholderText = qt?.Placeholder ?? string.Empty };
                    box.TextChanged += (_, _) =>
                    {
                        if (_mirrorSync || TextOf(entry).Text == box.Text) return;
                        _mirrorSync = true;
                        try { TextOf(entry).Text = box.Text; }
                        finally { _mirrorSync = false; }
                        if (!_loading) Edited?.Invoke();
                    };
                    AutomationProperties.SetName(box, (qt?.Label ?? entry.Label).TrimEnd(':'));
                    mirror.Text = box;
                    if (entry.Kind == "path_dir")
                    {
                        var pick = new Button { Content = qt?.Pick ?? "选择目录", VerticalAlignment = VerticalAlignment.Center };
                        pick.Click += async (_, _) =>
                        {
                            try { if (await _pickFolder!() is { } folder) box.Text = folder; }
                            catch (Exception) { /* typing is not possible in a read-only box, the primary editor still works */ }
                        };
                        var line = new Grid { ColumnSpacing = 8 };
                        line.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
                        line.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
                        line.Children.Add(box);
                        Grid.SetColumn(pick, 1);
                        line.Children.Add(pick);
                        mirror.Root = Hold(line);
                    }
                    else mirror.Root = Hold(box);
                    break;
                }
        }
        entry.Mirrors.Add(mirror);
        SyncMirrors(entry);
        return mirror.Root;
    }

    private Func<Task<string?>>? _pickFolder;

    private static ContentControl Hold(FrameworkElement editor) =>
        new() { Content = editor, IsTabStop = false, HorizontalContentAlignment = HorizontalAlignment.Stretch };

    private void SyncMirrors(Entry entry)
    {
        if (entry.Mirrors.Count == 0) return;
        var wasSync = _mirrorSync;
        _mirrorSync = true;
        try
        {
            foreach (var mirror in entry.Mirrors)
            {
                mirror.Root.IsEnabled = entry.Row.IsEnabled;
                if (mirror.Number is { } number && entry.Control is NumberBox primary)
                {
                    if (number.Maximum != primary.Maximum) number.Maximum = primary.Maximum;
                    if (number.Minimum != primary.Minimum) number.Minimum = primary.Minimum;
                    if (number.Value != primary.Value && !(double.IsNaN(number.Value) && double.IsNaN(primary.Value))) number.Value = primary.Value;
                    if (mirror.Note is { } note)
                    {
                        note.Text = entry.Note.Text;
                        note.Visibility = entry.Note.Visibility;
                    }
                }
                else if (mirror.Text is { } text && text.Text != TextOf(entry).Text) text.Text = TextOf(entry).Text;
            }
        }
        finally { _mirrorSync = wasSync; }
    }

    /// <summary>Shows the host's saved values (an object keyed like the table) and makes them the baseline.</summary>
    public void Load(JsonElement values)
    {
        if (values.ValueKind != JsonValueKind.Object) return;
        _baseline = values.Clone();
        _loading = true;
        try
        {
            ClearErrors();
            foreach (var entry in _entries.Values)
            {
                switch (entry.Kind)
                {
                    case "bool": ((CheckBox)entry.Control).IsChecked = _baseline.Bool(entry.Key); break;
                    case "int": ((NumberBox)entry.Control).Value = _baseline.Int(entry.Key); break;
                    case "float": ((NumberBox)entry.Control).Value = _baseline.Num(entry.Key); break;
                    default: TextOf(entry).Text = _baseline.Str(entry.Key); break;
                }
            }
        }
        finally { _loading = false; }
        Refresh();
    }

    /// <summary>The entries whose shown value differs from the baseline, in the shape <c>speech.update_params</c> takes.</summary>
    public Dictionary<string, object?> CollectChanges()
    {
        var changes = new Dictionary<string, object?>();
        if (_baseline.ValueKind != JsonValueKind.Object || _loading) return changes;
        foreach (var entry in _entries.Values)
        {
            switch (entry.Kind)
            {
                case "bool":
                    {
                        var now = ((CheckBox)entry.Control).IsChecked == true;
                        if (now != _baseline.Bool(entry.Key)) changes[entry.Key] = now;
                        break;
                    }
                case "int":
                    {
                        var value = ((NumberBox)entry.Control).Value;
                        if (double.IsNaN(value)) break;
                        var now = (long)Math.Round(value);
                        if (now != _baseline.Int(entry.Key)) changes[entry.Key] = now;
                        break;
                    }
                case "float":
                    {
                        var value = ((NumberBox)entry.Control).Value;
                        if (double.IsNaN(value)) break;
                        var now = Math.Round(value, Math.Max(0, entry.Decimals));
                        if (Math.Abs(now - _baseline.Num(entry.Key)) > 1e-9) changes[entry.Key] = now;
                        break;
                    }
                default:
                    {
                        var now = TextOf(entry).Text;
                        if (entry.Kind.StartsWith("path_")) now = now.Trim();
                        if (now != _baseline.Str(entry.Key)) changes[entry.Key] = now;
                        break;
                    }
            }
        }
        return changes;
    }

    /// <summary>The host's answer to a write becomes the baseline; the controls keep what they show (the user may be typing in them).</summary>
    public void Rebase(JsonElement values)
    {
        if (values.ValueKind == JsonValueKind.Object) _baseline = values.Clone();
    }

    /// <summary>Puts every entry back to the saved value (the page's "恢复高级参数默认值" shows the host's answer through <see cref="Load"/>).</summary>
    public void Revert()
    {
        if (_baseline.ValueKind == JsonValueKind.Object) Load(_baseline);
    }

    public void SetEnabled(bool enabled)
    {
        _enabled = enabled;
        Refresh();
    }

    /// <summary>
    /// Marks the entry the host rejected: its message appears under the field and its group opens. With <paramref name="focus"/> the field also comes into view and
    /// takes the focus (a save the user asked for); a write that follows typing leaves the focus where the user is. Returns false for a key this form does not have
    /// (the page then shows the message elsewhere).
    /// </summary>
    public bool ShowError(string key, string message, bool focus = true)
    {
        if (!_entries.TryGetValue(key, out var entry)) return false;
        ClearErrors();
        entry.Error.Text = message;
        entry.Error.Visibility = Visibility.Visible;
        _errorAt = entry;
        if (entry.Group >= 0 && entry.Group < _groups.Count && _groups[entry.Group].Section is { } section) SettingLayout.Expand(section);
        if (!focus) return true;
        entry.Row.StartBringIntoView();
        entry.Control.Focus(FocusState.Programmatic);
        return true;
    }

    public void ClearErrors()
    {
        if (_errorAt is null) return;
        _errorAt.Error.Visibility = Visibility.Collapsed;
        _errorAt.Error.Text = string.Empty;
        _errorAt = null;
    }

    /// <summary>Opens the group of <paramref name="key"/> (for example to show a changed value).</summary>
    public void Reveal(string key)
    {
        if (_entries.TryGetValue(key, out var entry) && entry.Group >= 0 && entry.Group < _groups.Count && _groups[entry.Group].Section is { } section)
            SettingLayout.Expand(section);
    }
}
