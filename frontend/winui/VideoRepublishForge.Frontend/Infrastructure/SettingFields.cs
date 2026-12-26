using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// One editable host setting. A field remembers the value the host last reported and only
/// contributes to an update when the user changed it, so untouched settings are never sent
/// (and never overwritten). Fields hold no authority: the host validates and normalizes.
/// </summary>
internal abstract class SettingField
{
    protected SettingField(string key, string label, string? help = null)
    {
        Key = key;
        Label = label;
        Help = help;
    }

    public string Key { get; }
    public string Label { get; }
    public string? Help { get; init; }

    /// <summary>The <see cref="IconMap"/> name of the Qt setting card's icon (null: no icon).</summary>
    public string? Icon { get; init; }
    public abstract FrameworkElement Editor { get; }
    public abstract void Load(JsonElement values);
    protected abstract object? Current { get; }
    protected object? Loaded { get; set; }
    public virtual bool Changed => !Equals(Current, Loaded);
    public virtual void SetEnabled(bool enabled) { if (Editor is Control control) control.IsEnabled = enabled; }

    /// <summary>Raised whenever the user (or code) changes the editor: the page counts unsaved edits from it. Loading from the host raises it too, so the page ignores it while it loads.</summary>
    public event Action? Edited;
    protected void RaiseEdited() => Edited?.Invoke();

    /// <summary>
    /// The host's saved value became <paramref name="values"/> while this field may hold a draft (another page saved a setting): the draft stays in the editor, but
    /// "changed" is measured against the new saved value from now on.
    /// </summary>
    public virtual void Rebase(JsonElement values) { }

    /// <summary>A big editor (a list, several controls) takes the whole width under its title instead of sitting at the right of a setting row.</summary>
    public virtual bool Wide => false;

    /// <summary>True for an editor that is typed into: the page waits for a pause in typing before it writes the value (a click or a choice is written at once).</summary>
    public virtual bool Typed => false;

    public virtual bool TryCollect(out object? value)
    {
        value = Current;
        return Changed;
    }
}

internal sealed class ToggleField : SettingField
{
    private readonly ToggleSwitch? _toggle;
    private readonly CheckBox? _check;

    /// <param name="checkLabel">When given, the editor is a check box with this text (Qt's "开启" / "启用" cards); otherwise a switch.</param>
    public ToggleField(string key, string label, string? help = null, string? checkLabel = null) : base(key, label, help)
    {
        if (checkLabel is null)
        {
            _toggle = new ToggleSwitch { OnContent = "开", OffContent = "关" };
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_toggle, label);
            _toggle.Toggled += (_, _) => RaiseEdited();
        }
        else
        {
            _check = new CheckBox { Content = checkLabel, MinWidth = 0 };
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_check, label);
            _check.Checked += (_, _) => RaiseEdited();
            _check.Unchecked += (_, _) => RaiseEdited();
        }
    }

    public ToggleField(string key, string label, string? help, string onText, string offText) : this(key, label, help)
    {
        _toggle!.OnContent = onText;
        _toggle.OffContent = offText;
    }

    public override FrameworkElement Editor => (FrameworkElement?)_toggle ?? _check!;
    public bool IsOn => _toggle?.IsOn ?? _check!.IsChecked == true;
    public override void Rebase(JsonElement values) => Loaded = values.Bool(Key);
    public void SetOn(bool on) { if (_toggle is not null) _toggle.IsOn = on; else _check!.IsChecked = on; }
    protected override object? Current => IsOn;
    public override void Load(JsonElement values)
    {
        var value = values.Bool(Key);
        SetOn(value);
        Loaded = value;
    }
}

internal sealed class IntField : SettingField
{
    private readonly NumberBox _box;
    private readonly FrameworkElement _editor;
    private readonly TextBlock? _suffix;

    /// <param name="suffix">Unit text after the number (Qt's spin box suffix, e.g. " 条"); it can be changed with <see cref="SetSuffix"/>.</param>
    public IntField(string key, string label, int minimum, int maximum, string? help = null, string? suffix = null) : base(key, label, help)
    {
        _box = new NumberBox
        {
            Minimum = minimum, Maximum = maximum, SmallChange = 1, LargeChange = 10,
            SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Inline, MinWidth = 140,
            ValidationMode = NumberBoxValidationMode.InvalidInputOverwritten,
        };
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_box, label);
        _box.ValueChanged += (_, _) => RaiseEdited();
        if (suffix is null) _editor = _box;
        else
        {
            _suffix = new TextBlock { Text = suffix.Trim(), VerticalAlignment = VerticalAlignment.Center, Style = (Style)Application.Current.Resources["VrfMutedTextStyle"] };
            var grid = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
            grid.Children.Add(_box);
            grid.Children.Add(_suffix);
            _editor = grid;
        }
    }
    public override FrameworkElement Editor => _editor;
    public override void SetEnabled(bool enabled) => _box.IsEnabled = enabled;
    public void SetSuffix(string suffix) { if (_suffix is not null) _suffix.Text = suffix.Trim(); }
    public override void Rebase(JsonElement values) => Loaded = values.Int(Key);
    public void SetValue(long value) => _box.Value = value;
    protected override object? Current => double.IsNaN(_box.Value) ? Loaded : (long)Math.Round(_box.Value);
    public override void Load(JsonElement values)
    {
        var value = values.Int(Key);
        _box.Value = value;
        Loaded = value;
    }
}

internal sealed class DoubleField : SettingField
{
    private readonly NumberBox _box;
    public DoubleField(string key, string label, double minimum, double maximum, double step, string? help = null) : base(key, label, help)
    {
        _box = new NumberBox
        {
            Minimum = minimum, Maximum = maximum, SmallChange = step, LargeChange = step * 5,
            SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Inline, MinWidth = 140,
            ValidationMode = NumberBoxValidationMode.InvalidInputOverwritten,
        };
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_box, label);
        _box.ValueChanged += (_, _) => RaiseEdited();
    }
    public override FrameworkElement Editor => _box;
    public override void Rebase(JsonElement values) => Loaded = Math.Round(values.Num(Key), 4);
    protected override object? Current => double.IsNaN(_box.Value) ? Loaded : Math.Round(_box.Value, 4);
    public override void Load(JsonElement values)
    {
        var value = Math.Round(values.Num(Key), 4);
        _box.Value = value;
        Loaded = value;
    }
}

/// <summary>
/// A ratio from 0 to 1 that the user reads and types as a whole percentage (Qt shows the prompt similarity as 0-100 %). The host keeps
/// the fraction; a stored value with more than two decimals is shown rounded and counts as unchanged until the user edits it.
/// </summary>
internal sealed class PercentField : SettingField
{
    private readonly NumberBox _box;
    private readonly FrameworkElement _editor;

    /// <param name="suffix">Unit text after the number (Qt's "%" suffix).</param>
    public PercentField(string key, string label, string? help = null, string? suffix = null) : base(key, label, help)
    {
        _box = new NumberBox
        {
            Minimum = 0, Maximum = 100, SmallChange = 1, LargeChange = 10,
            SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Inline, MinWidth = 140,
            ValidationMode = NumberBoxValidationMode.InvalidInputOverwritten,
        };
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_box, label + "（百分比）");
        _box.ValueChanged += (_, _) => RaiseEdited();
        if (suffix is null) _editor = _box;
        else
        {
            var line = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
            line.Children.Add(_box);
            line.Children.Add(new TextBlock { Text = suffix, VerticalAlignment = VerticalAlignment.Center, Style = (Style)Application.Current.Resources["VrfMutedTextStyle"] });
            _editor = line;
        }
    }
    public override FrameworkElement Editor => _editor;
    public override void SetEnabled(bool enabled) => _box.IsEnabled = enabled;
    public override void Rebase(JsonElement values) => Loaded = Math.Round(Math.Round(Math.Clamp(values.Num(Key), 0, 1) * 100) / 100.0, 4);
    protected override object? Current => double.IsNaN(_box.Value) ? Loaded : Math.Round(Math.Round(_box.Value) / 100.0, 4);
    public override void Load(JsonElement values)
    {
        var percent = Math.Round(Math.Clamp(values.Num(Key), 0, 1) * 100);
        _box.Value = percent;
        Loaded = Math.Round(percent / 100.0, 4);
    }
}

internal sealed class TextField : SettingField
{
    private readonly TextBox _box = new() { MinWidth = 280, MaxWidth = 560, HorizontalAlignment = HorizontalAlignment.Left };
    public TextField(string key, string label, string? placeholder = null, string? help = null) : base(key, label, help)
    {
        _box.PlaceholderText = placeholder ?? string.Empty;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_box, label);
        _box.TextChanged += (_, _) => RaiseEdited();
    }
    public override FrameworkElement Editor => _box;
    public override bool Typed => true;
    public override void Rebase(JsonElement values) => Loaded = values.Str(Key);
    public string Text => _box.Text;
    public void SetText(string text) => _box.Text = text;
    protected override object? Current => _box.Text.Trim();
    public override void Load(JsonElement values)
    {
        var value = values.Str(Key);
        _box.Text = value;
        Loaded = value;
    }
}

internal sealed class ChoiceField : SettingField
{
    private readonly ComboBox _combo = new() { MinWidth = 220 };
    private readonly List<(string Value, string Label)> _choices;
    private readonly bool _editable;
    private readonly Func<string>? _typed;

    public ChoiceField(string key, string label, IEnumerable<(string Value, string Label)> choices, bool editable = false, string? help = null)
        : base(key, label, help)
    {
        _choices = choices.ToList();
        _editable = editable;
        _combo.IsEditable = editable;
        foreach (var choice in _choices) _combo.Items.Add(choice.Label);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_combo, label);
        _combo.SelectionChanged += (_, _) => RaiseEdited();
        if (editable)
        {
            _combo.TextSubmitted += (_, _) => RaiseEdited();
            _combo.LostFocus += (_, _) => RaiseEdited();
            _typed = EditableCombo.Track(_combo, RaiseEdited);   // a shortcut can save while the entry is still being typed
        }
    }

    public override void Rebase(JsonElement values) =>
        Loaded = values.TryGet(Key, out var element) && element.ValueKind == JsonValueKind.Number ? element.GetInt64().ToString() : values.Str(Key);

    public override FrameworkElement Editor => _combo;
    public override bool Typed => _editable;
    public event Action<string>? ValueChanged;

    public void ReplaceChoices(IEnumerable<(string Value, string Label)> choices)
    {
        var keep = Value;
        _choices.Clear();
        _choices.AddRange(choices);
        _combo.Items.Clear();
        foreach (var choice in _choices) _combo.Items.Add(choice.Label);
        Value = keep;
    }

    public string Value
    {
        get
        {
            if (_editable && _typed is not null)
            {
                var typed = _typed().Trim();
                if (typed.Length > 0)
                {
                    var match = _choices.FindIndex(choice => choice.Label == typed);
                    return match >= 0 ? _choices[match].Value : typed;
                }
            }
            if (_combo.SelectedIndex >= 0 && _combo.SelectedIndex < _choices.Count) return _choices[_combo.SelectedIndex].Value;
            return _editable ? (_combo.Text ?? string.Empty).Trim() : (Loaded as string ?? string.Empty);
        }
        set
        {
            var index = _choices.FindIndex(choice => choice.Value == value);
            if (index >= 0) _combo.SelectedIndex = index;
            else if (_editable) { _combo.SelectedIndex = -1; _combo.Text = value; }
            else _combo.SelectedIndex = -1;
        }
    }

    protected override object? Current => Value;

    public override void Load(JsonElement values)
    {
        var text = values.TryGet(Key, out var element) && element.ValueKind == JsonValueKind.Number
            ? element.GetInt64().ToString() : values.Str(Key);
        Value = text;
        Loaded = text;
        _combo.SelectionChanged -= OnChanged;
        _combo.SelectionChanged += OnChanged;
    }

    /// <summary>Numeric-valued choices (for example batch_mode_index) are sent back as integers.</summary>
    public bool Numeric { get; init; }

    public override bool TryCollect(out object? value)
    {
        value = Numeric && long.TryParse(Value, out var number) ? number : Value;
        return Changed;
    }

    private void OnChanged(object sender, SelectionChangedEventArgs e) => ValueChanged?.Invoke(Value);
}

/// <summary>
/// A secret that is only ever typed in: its stored value is never received. Like the Qt key box the entry is written when it is finished (the box loses the
/// focus or Enter is pressed), not on every key; "清除已保存的密钥" writes at once.
/// </summary>
internal sealed class SecretField
{
    private readonly PasswordBox _box = new() { MinWidth = 280, MaxWidth = 560, HorizontalAlignment = HorizontalAlignment.Left, PlaceholderText = "sk-..." };
    private readonly TextBlock _status = new() { FontSize = 12 };
    private readonly Button _clear = new() { Content = "清除已保存的密钥" };
    private bool _configured;
    private bool _clearRequested;

    public SecretField(string key, string label)
    {
        Key = key;
        Label = label;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_box, label);
        _clear.Click += (_, _) =>
        {
            _clearRequested = true;
            _box.Password = string.Empty;
            Refresh();
            Committed?.Invoke();
        };
        _box.PasswordChanged += (_, _) => { if (_box.Password.Length > 0) _clearRequested = false; Refresh(); };
        _box.LostFocus += (_, _) => { if (HasNewSecret) Committed?.Invoke(); };
        _box.KeyDown += (_, e) =>
        {
            if (e.Key == Windows.System.VirtualKey.Enter && HasNewSecret) Committed?.Invoke();
        };
        Editor = new StackPanel { Spacing = 6, Children = { _box, _status, _clear } };
    }

    /// <summary>Raised when the typed key is finished or "clear" is chosen (the key itself is never passed on).</summary>
    public event Action? Committed;

    /// <summary>Raised on every change of the box or the status (the page refreshes what depends on it).</summary>
    public event Action? Edited;

    /// <summary>True when saving would replace or clear the stored key.</summary>
    public bool Changed => HasNewSecret || ClearRequested;

    public string Key { get; }
    public string Label { get; }
    public FrameworkElement Editor { get; }

    public void Load(JsonElement secrets)
    {
        _configured = secrets.Obj(Key).Bool("configured");
        _clearRequested = false;
        _box.Password = string.Empty;
        Refresh();
    }

    /// <summary>The saved state after a write: keeps what was typed since (a newer entry is still to be written).</summary>
    public void Rebase(JsonElement secrets, string writtenSecret)
    {
        _configured = secrets.Obj(Key).Bool("configured");
        if (_box.Password == writtenSecret) _box.Password = string.Empty;
        _clearRequested = false;
        Refresh();
    }

    private void Refresh()
    {
        _status.Text = _clearRequested ? "将清除已保存的密钥。"
            : _box.Password.Length > 0 ? "输入完成后自动保存。"
            : _configured ? "已配置（出于安全不显示）。" : "未配置。";
        _clear.IsEnabled = _configured && !_clearRequested;
        Edited?.Invoke();
    }

    public bool HasNewSecret => _box.Password.Length > 0;
    public string NewSecret => _box.Password;
    public bool ClearRequested => _clearRequested;
    public void Wipe() { _box.Password = string.Empty; }
    public void SetEnabled(bool enabled) { _box.IsEnabled = enabled; _clear.IsEnabled = enabled && _configured && !_clearRequested; }
}

/// <summary>
/// Builds the settings groups the way the Qt page lays them out: a group title, then one card per setting (<see cref="Card"/>/<see cref="Block"/>: icon,
/// title and explanation left, control right; under 560 px the control moves below), or - for the speech forms - ONE card holding form rows
/// (<see cref="FormSection"/>/<see cref="FormRow"/>). A row is one control (<see cref="ContentControl"/>) so a page can show, hide or disable it as a unit.
/// </summary>
internal static class SettingLayout
{
    private static Style S(string key) => (Style)Application.Current.Resources[key];

    /// <summary>A group of the Qt page: its title and its cards (Qt's SettingCardGroup). <paramref name="description"/> is only used by the few places that really need a line under the title.</summary>
    public static StackPanel Section(string title, string? description, IEnumerable<FrameworkElement> rows)
    {
        var panel = new StackPanel { Spacing = 0 };
        var heading = new StackPanel { Spacing = 2, Margin = new Thickness(0, 0, 0, 8) };
        heading.Children.Add(new TextBlock { Text = title, Style = S("VrfSectionTitleStyle"), TextWrapping = TextWrapping.Wrap });
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetHeadingLevel(heading, Microsoft.UI.Xaml.Automation.Peers.AutomationHeadingLevel.Level2);
        if (!string.IsNullOrEmpty(description)) heading.Children.Add(new TextBlock { Text = description, Style = S("VrfMutedTextStyle"), TextWrapping = TextWrapping.Wrap });
        panel.Children.Add(heading);
        foreach (var row in rows) panel.Children.Add(row);
        return panel;
    }

    /// <summary>A card of a group: a rounded surface, the card is the hide/show/disable unit.</summary>
    private static ContentControl Cardify(FrameworkElement content)
    {
        var card = new Border { Style = S("VrfCardStyle"), Padding = new Thickness(16, 6, 16, 6), Child = content };
        return new ContentControl { Content = card, IsTabStop = false, HorizontalContentAlignment = HorizontalAlignment.Stretch, Padding = new Thickness(0), Margin = new Thickness(0, 0, 0, 4) };
    }

    /// <summary>A setting card: icon, title and explanation left, the control right (or below on a narrow card).</summary>
    public static FrameworkElement Row(string label, string? help, FrameworkElement editor, string? icon = null) =>
        Cardify(new Controls.SettingRow { Title = label, Description = help ?? string.Empty, Field = editor, IconName = icon ?? string.Empty });

    /// <summary>A setting card whose control is wide (lists, composite editors): icon, title and explanation with the control below at full width.</summary>
    public static FrameworkElement Block(string label, string? help, FrameworkElement editor, string? icon = null) =>
        Cardify(new Controls.SettingRow { Title = label, Description = help ?? string.Empty, Field = editor, IconName = icon ?? string.Empty, ForceStacked = true });

    public static FrameworkElement Row(SettingField field) =>
        field.Wide ? Block(field.Label, field.Help, field.Editor, field.Icon) : Row(field.Label, field.Help, field.Editor, field.Icon);

    /// <summary>One form row of a <see cref="FormSection"/>: label left, control right, a thin rule above (hidden on the first row).</summary>
    public static FrameworkElement FormRow(string label, string? help, FrameworkElement editor, bool stacked = false)
    {
        var host = new Grid();
        host.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        host.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        var content = new Controls.SettingRow { Title = label, Description = help ?? string.Empty, Field = editor, ForceStacked = stacked };
        Grid.SetRow(content, 1);
        host.Children.Add(new Border { Style = S("VrfDividerStyle") });
        host.Children.Add(content);
        return new ContentControl { Content = host, IsTabStop = false, HorizontalContentAlignment = HorizontalAlignment.Stretch, Padding = new Thickness(0) };
    }

    public static FrameworkElement FormRow(SettingField field) => FormRow(field.Label, field.Help, field.Editor, field.Wide);

    /// <summary>
    /// Qt's FormSettingSection: the title, then ONE card holding the form rows (an optional first row has no rule above it). A <paramref name="collapsible"/> section
    /// has Qt's button at the right of the title row ("收起" while it is open, "展开" while it is folded; the title may be left out, the button stays). The
    /// folded state is only kept while the page lives, as in Qt.
    /// </summary>
    public static StackPanel FormSection(string title, IEnumerable<FrameworkElement> rows, bool showTitle = true, bool collapsible = false, bool expanded = true)
    {
        var panel = new StackPanel { Spacing = 0 };
        var body = new StackPanel { Spacing = 0 };
        var first = true;
        foreach (var row in rows)
        {
            if (first && row is ContentControl { Content: Grid grid } && grid.Children.Count > 0 && grid.Children[0] is Border) grid.Children[0].Visibility = Visibility.Collapsed;
            first = false;
            body.Children.Add(row);
        }
        var card = new Border { Style = S("VrfCardStyle"), Padding = new Thickness(16, 4, 16, 4), Child = body };
        if (showTitle || collapsible)
        {
            var header = new Grid { Margin = new Thickness(0, 0, 0, 8), ColumnSpacing = 8 };
            header.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            header.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            if (showTitle)
            {
                var heading = new TextBlock { Text = title, Style = S("VrfSectionTitleStyle"), TextWrapping = TextWrapping.Wrap, VerticalAlignment = VerticalAlignment.Center };
                Microsoft.UI.Xaml.Automation.AutomationProperties.SetHeadingLevel(heading, Microsoft.UI.Xaml.Automation.Peers.AutomationHeadingLevel.Level2);
                header.Children.Add(heading);
            }
            if (collapsible)
            {
                var toggle = new Button { Style = S("VrfSubtleButtonStyle"), Content = expanded ? "收起" : "展开", VerticalAlignment = VerticalAlignment.Center };
                Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(toggle, "展开或收起" + title);
                Grid.SetColumn(toggle, 1);
                header.Children.Add(toggle);
                card.Visibility = expanded ? Visibility.Visible : Visibility.Collapsed;
                var open = expanded;
                void SetOpen(bool value, bool animate)
                {
                    open = value;
                    toggle.Content = open ? "收起" : "展开";
                    Controls.AnimatedVisibility.SetShown(card, open, animate);
                    Microsoft.UI.Xaml.Automation.AutomationProperties.SetItemStatus(card, open ? "已展开" : "已收起");
                }
                toggle.Click += (_, _) => SetOpen(!open, animate: true);
                panel.Tag = new Action<bool>(value => { if (value != open) SetOpen(value, animate: false); });
            }
            panel.Children.Add(header);
        }
        panel.Children.Add(card);
        return panel;
    }

    /// <summary>Hides the thin rule above a form row (the first row of a card has none).</summary>
    public static void HideFirstRule(FrameworkElement row)
    {
        if (row is ContentControl { Content: Grid grid } && grid.Children.Count > 0 && grid.Children[0] is Border) grid.Children[0].Visibility = Visibility.Collapsed;
    }

    /// <summary>Opens a folded <see cref="FormSection"/> (for example to show a value the host refused).</summary>
    public static void Expand(StackPanel section)
    {
        if (section.Tag is Action<bool> set) set(true);
    }

    /// <summary>Replaces the explanation line of a card made by <see cref="Row(string, string?, FrameworkElement, string?)"/>.</summary>
    public static void SetHelp(FrameworkElement row, string help)
    {
        if (row is ContentControl { Content: Border { Child: Controls.SettingRow setting } }) setting.Description = help;
    }

    /// <summary>Shows or hides a row made by this class, with the short height transition unless <paramref name="animate"/> is false.</summary>
    public static void SetShown(FrameworkElement row, bool shown, bool animate) => Controls.AnimatedVisibility.SetShown(row, shown, animate);

    /// <summary>Enables or disables a whole row (the editors inside keep their own state for when it is enabled again).</summary>
    public static void SetEnabled(FrameworkElement row, bool enabled) { if (row is Control control) control.IsEnabled = enabled; }
}
