using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// The text of an editable <see cref="ComboBox"/> while it is being typed: the control's own <c>Text</c> only changes when the entry is committed (Enter,
/// losing the focus), so a shortcut such as Ctrl+S would save the old value. This reads the control's inner text box.
/// </summary>
internal static class EditableCombo
{
    public static Func<string> Track(ComboBox combo, Action edited)
    {
        TextBox? inner = null;
        combo.Loaded += (_, _) =>
        {
            if (inner is not null) return;
            inner = Find(combo);
            if (inner is not null) inner.TextChanged += (_, _) => edited();
        };
        return () => inner?.Text ?? combo.Text ?? string.Empty;
    }

    private static TextBox? Find(DependencyObject parent)
    {
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(parent); i++)
        {
            var child = VisualTreeHelper.GetChild(parent, i);
            if (child is TextBox box) return box;
            if (Find(child) is { } found) return found;
        }
        return null;
    }
}

/// <summary>
/// Choices shown as radio buttons (Qt's RadioButton rows). In <paramref name="boolMode"/> the two choices stand for false / true of a boolean setting
/// (the sent value is a boolean); otherwise the choice value is the setting's string.
/// </summary>
internal sealed class RadioChoiceField : SettingField
{
    private readonly RadioButtons _radios = new() { MaxColumns = 3 };
    private readonly List<(string Value, string Label)> _choices;
    private readonly bool _boolMode;

    public RadioChoiceField(string key, string label, IEnumerable<(string Value, string Label)> choices, bool boolMode = false, string? help = null) : base(key, label, help)
    {
        _choices = choices.ToList();
        _boolMode = boolMode;
        foreach (var choice in _choices) _radios.Items.Add(choice.Label);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_radios, label);
        _radios.SelectionChanged += (_, _) => RaiseEdited();
    }

    public override FrameworkElement Editor => _radios;
    public override void SetEnabled(bool enabled) => _radios.IsEnabled = enabled;
    public string Value => _radios.SelectedIndex >= 0 && _radios.SelectedIndex < _choices.Count ? _choices[_radios.SelectedIndex].Value : string.Empty;
    public bool IsSecond => _radios.SelectedIndex == 1;
    protected override object? Current => Value;

    private string Read(JsonElement values) => _boolMode ? (values.Bool(Key) ? "true" : "false") : values.Str(Key);

    public override void Rebase(JsonElement values) => Loaded = Read(values);

    public override void Load(JsonElement values)
    {
        var text = Read(values);
        _radios.SelectedIndex = _choices.FindIndex(choice => choice.Value == text);
        Loaded = text;
    }

    public override bool TryCollect(out object? value)
    {
        value = _boolMode ? Value == "true" : Value;
        return Changed;
    }
}

/// <summary>A whole percentage (0-100) edited with a slider and shown next to it ("60 %"): the layer opacities. The text never fades with the value.</summary>
internal sealed class SliderField : SettingField
{
    private readonly Slider _slider = new() { Minimum = 0, Maximum = 100, StepFrequency = 1, SmallChange = 1, LargeChange = 10, MinWidth = 160, MaxWidth = 240, HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly TextBlock _value = new() { MinWidth = 44, TextAlignment = Microsoft.UI.Xaml.TextAlignment.Right, VerticalAlignment = VerticalAlignment.Center };
    private readonly Grid _editor = new() { ColumnSpacing = 10 };

    public SliderField(string key, string label, string? help = null) : base(key, label, help)
    {
        _editor.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        _editor.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        _value.Style = (Style)Application.Current.Resources["VrfBodyTextStyle"];
        Grid.SetColumn(_value, 1);
        _editor.Children.Add(_slider);
        _editor.Children.Add(_value);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_slider, label + "（百分比）");
        _slider.ThumbToolTipValueConverter = new PercentConverter();
        _slider.ValueChanged += (_, _) => { ShowValue(); RaiseEdited(); };
        ShowValue();
    }

    private void ShowValue() => _value.Text = $"{(long)Math.Round(_slider.Value)} %";

    public override FrameworkElement Editor => _editor;
    public override void SetEnabled(bool enabled) => _slider.IsEnabled = enabled;
    public void SetValue(long value) => _slider.Value = Math.Clamp(value, 0, 100);
    public int Value => (int)Math.Round(_slider.Value);
    protected override object? Current => (long)Math.Round(_slider.Value);
    public override void Load(JsonElement values)
    {
        var value = Math.Clamp(values.Int(Key), 0, 100);
        _slider.Value = value;
        Loaded = value;
    }
    public override void Rebase(JsonElement values) => Loaded = Math.Clamp(values.Int(Key), 0, 100);

    private sealed class PercentConverter : Microsoft.UI.Xaml.Data.IValueConverter
    {
        public object Convert(object value, Type targetType, object parameter, string language) => $"{(long)Math.Round((double)value)} %";
        public object ConvertBack(object value, Type targetType, object parameter, string language) => throw new NotSupportedException();
    }
}

/// <summary>
/// A whole percentage (0-100) edited like the Qt layer-opacity cards: a combo box of presets (the last one is "自定义") and a number box beside it. Choosing a
/// preset fills the number; a number that matches no preset selects "自定义". The text never fades with the value.
/// </summary>
internal sealed class OpacityField : SettingField
{
    private readonly ComboBox _combo = new() { Width = 170 };
    private readonly NumberBox _box = new()
    {
        Minimum = 0, Maximum = 100, SmallChange = 1, LargeChange = 10, Width = 140,
        SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Inline, ValidationMode = NumberBoxValidationMode.InvalidInputOverwritten,
    };
    private readonly (int? Value, string Label)[] _presets;
    private readonly WrapPanel _editor = new() { HorizontalSpacing = 8, VerticalSpacing = 6 };
    private bool _sync;

    public OpacityField(string key, string label, string? help, params (int? Value, string Label)[] presets) : base(key, label, help)
    {
        _presets = presets;
        foreach (var preset in presets) _combo.Items.Add(preset.Label);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_combo, label + "预设");
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_box, label + "（百分比）");
        var percent = new TextBlock { Text = "%", VerticalAlignment = VerticalAlignment.Center, Style = (Style)Application.Current.Resources["VrfMutedTextStyle"] };
        var number = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 6 };
        number.Children.Add(_box);
        number.Children.Add(percent);
        _editor.Children.Add(_combo);
        _editor.Children.Add(number);
        _combo.SelectionChanged += (_, _) =>
        {
            if (_sync || _combo.SelectedIndex < 0) return;
            if (_presets[_combo.SelectedIndex].Value is { } value) { _sync = true; _box.Value = value; _sync = false; RaiseEdited(); }
        };
        _box.ValueChanged += (_, _) =>
        {
            if (_sync) return;
            SelectPreset();
            RaiseEdited();
        };
    }

    private void SelectPreset()
    {
        var value = double.IsNaN(_box.Value) ? -1 : (int)Math.Round(_box.Value);
        var index = Array.FindIndex(_presets, preset => preset.Value == value);
        if (index < 0) index = _presets.Length - 1;
        _sync = true;
        _combo.SelectedIndex = index;
        _sync = false;
    }

    public override FrameworkElement Editor => _editor;
    public override void SetEnabled(bool enabled) { _combo.IsEnabled = enabled; _box.IsEnabled = enabled; }
    public int Value => double.IsNaN(_box.Value) ? 0 : (int)Math.Round(_box.Value);
    public void SetValue(long value)
    {
        _sync = true;
        _box.Value = Math.Clamp(value, 0, 100);
        _sync = false;
        SelectPreset();
        RaiseEdited();
    }
    protected override object? Current => double.IsNaN(_box.Value) ? Loaded : (long)Math.Round(_box.Value);
    public override void Load(JsonElement values)
    {
        var value = Math.Clamp(values.Int(Key), 0, 100);
        _sync = true;
        _box.Value = value;
        _sync = false;
        SelectPreset();
        Loaded = value;
    }
    public override void Rebase(JsonElement values) => Loaded = Math.Clamp(values.Int(Key), 0, 100);
}

/// <summary>
/// The accent colour: round swatches of the presets (the chosen one has a ring and is named in words), a "#RRGGBB" box and a colour picker for any other colour.
/// The saved value is the "#rrggbb" text; the host validates it.
/// </summary>
internal sealed class AccentField : SettingField
{
    private readonly TextBox _hex = new() { MinWidth = 110, MaxWidth = 140, PlaceholderText = "#RRGGBB", HorizontalAlignment = HorizontalAlignment.Left };
    private readonly WrapPanel _swatches = new() { HorizontalSpacing = 4, VerticalSpacing = 4 };
    private readonly TextBlock _name = new() { VerticalAlignment = VerticalAlignment.Center };
    private readonly ColorPicker _picker = new()
    {
        IsAlphaEnabled = false, IsMoreButtonVisible = false, IsColorChannelTextInputVisible = false, IsHexInputVisible = false, IsColorPreviewVisible = true,
        ColorSpectrumShape = ColorSpectrumShape.Ring,
    };
    private readonly StackPanel _editor = new() { Spacing = 8 };
    private readonly Button _custom;
    private List<(string Name, string Color)> _presets = new();
    private bool _sync;

    public AccentField(string key, string label) : base(key, label)
    {
        _name.Style = (Style)Application.Current.Resources["VrfMutedTextStyle"];
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_hex, label + "（#RRGGBB）");
        _hex.TextChanged += (_, _) => { if (!_sync) { Refresh(); RaiseEdited(); } };
        _picker.ColorChanged += (_, e) =>
        {
            if (_sync) return;
            _hex.Text = Hex(e.NewColor);
        };
        _custom = new Button { Content = "自选颜色…" };
        _custom.Flyout = new Flyout { Content = _picker };
        var line = new WrapPanel { HorizontalSpacing = 8, VerticalSpacing = 6 };
        line.Children.Add(_hex);
        line.Children.Add(_custom);
        line.Children.Add(_name);
        _editor.Children.Add(_swatches);
        _editor.Children.Add(line);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_editor, label);
    }

    public override bool Wide => true;
    public override bool Typed => true;
    public override FrameworkElement Editor => _editor;
    public override void SetEnabled(bool enabled) { _hex.IsEnabled = enabled; _custom.IsEnabled = enabled; foreach (var swatch in _swatches.Children) ((Control)swatch).IsEnabled = enabled; }
    public void SetText(string text) => _hex.Text = text;
    public string HexText => _hex.Text.Trim();
    protected override object? Current => _hex.Text.Trim();
    public override bool Changed => !string.Equals(_hex.Text.Trim(), Loaded as string, StringComparison.OrdinalIgnoreCase);
    public override void Load(JsonElement values)
    {
        var value = values.Str(Key);
        _hex.Text = value;
        Loaded = value;
        Refresh();
    }
    public override void Rebase(JsonElement values) => Loaded = values.Str(Key);

    /// <summary>The presets the host offers (name and "#rrggbb").</summary>
    public void SetPresets(IEnumerable<(string Name, string Color)> presets)
    {
        _presets = presets.ToList();
        _swatches.Children.Clear();
        foreach (var (name, color) in _presets)
        {
            var captured = color;
            var disc = new Microsoft.UI.Xaml.Shapes.Ellipse { Width = 20, Height = 20, StrokeThickness = 1 };
            if (AppearanceMath.TryParseHex(color, out var rgb)) disc.Fill = new SolidColorBrush(Windows.UI.Color.FromArgb(255, rgb.R, rgb.G, rgb.B));
            disc.Stroke = new SolidColorBrush(Windows.UI.Color.FromArgb(90, 128, 128, 128));
            var swatch = new Button { Content = disc, Style = (Style)Application.Current.Resources["VrfSwatchStyle"], Tag = color };
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(swatch, $"强调色 {name} {color}");
            ToolTipService.SetToolTip(swatch, $"{name} {color}");
            swatch.Click += (_, _) => _hex.Text = captured;
            _swatches.Children.Add(swatch);
        }
        Refresh();
    }

    private void Refresh()
    {
        var text = _hex.Text.Trim();
        var valid = AppearanceMath.TryParseHex(text, out var rgb);
        foreach (var child in _swatches.Children)
        {
            if (child is not Button swatch) continue;
            var selected = valid && string.Equals(swatch.Tag as string, text, StringComparison.OrdinalIgnoreCase);
            var style = (Style)Application.Current.Resources[selected ? "VrfSwatchSelectedStyle" : "VrfSwatchStyle"];
            if (!ReferenceEquals(swatch.Style, style)) swatch.Style = style;
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetItemStatus(swatch, selected ? "当前" : string.Empty);
        }
        var preset = _presets.FirstOrDefault(item => string.Equals(item.Color, text, StringComparison.OrdinalIgnoreCase));
        _name.Text = !valid ? "颜色无效，请输入 #RRGGBB" : preset.Name is { Length: > 0 } ? $"当前：{preset.Name}" : "当前：自选颜色";
        if (valid)
        {
            _sync = true;
            _picker.Color = Windows.UI.Color.FromArgb(255, rgb.R, rgb.G, rgb.B);
            _sync = false;
        }
    }

    private static string Hex(Windows.UI.Color color) => $"#{color.R:x2}{color.G:x2}{color.B:x2}";
}

/// <summary>
/// The list of custom model names shared by the main and backup API (a setting of its own, saved with the API configuration). It has no editor of its
/// own: the model boxes add to it and remove from it, and its changes count as one unsaved edit.
/// </summary>
internal sealed class CustomModelsField : SettingField
{
    private readonly List<string> _models = new();
    private readonly Border _none = new() { Visibility = Visibility.Collapsed };

    public CustomModelsField(string key, string label) : base(key, label) { }

    public IReadOnlyList<string> Models => _models;
    public override FrameworkElement Editor => _none;
    protected override object? Current => string.Join("\n", _models.OrderBy(item => item, StringComparer.Ordinal));
    public bool Contains(string model) => _models.Contains(model);

    public event Action? ListChanged;

    public bool Add(string model)
    {
        if (model.Length == 0 || model.Length > 2000 || model.Contains('\n') || _models.Contains(model)) return false;
        _models.Add(model);
        _models.Sort(StringComparer.Ordinal);
        ListChanged?.Invoke();
        RaiseEdited();
        return true;
    }

    public bool Remove(string model)
    {
        if (!_models.Remove(model)) return false;
        ListChanged?.Invoke();
        RaiseEdited();
        return true;
    }

    public void Clear()
    {
        if (_models.Count == 0) return;
        _models.Clear();
        ListChanged?.Invoke();
        RaiseEdited();
    }

    public override void Load(JsonElement values)
    {
        _models.Clear();
        _models.AddRange(values.Strings(Key).Distinct().OrderBy(item => item, StringComparer.Ordinal));
        Loaded = Current;
        ListChanged?.Invoke();
        RaiseEdited();
    }

    public override void Rebase(JsonElement values) => Loaded = string.Join("\n", values.Strings(Key).Distinct().OrderBy(item => item, StringComparer.Ordinal));

    public override bool TryCollect(out object? value)
    {
        value = _models.Distinct().OrderBy(item => item, StringComparer.Ordinal).ToList();
        return Changed;
    }
}

/// <summary>
/// The model of one API, laid out like Qt's model picker: ONE editable box (entries: the custom list and the models fetched from the service; a fetched one that
/// is not in the list is not saved), a row "从服务器拉取 / 移出列表 / 移除所有", a row with a box "添加模型名" and "添加", and a status line.
/// The saved value is the box's text; the custom list is saved with the API configuration.
/// </summary>
internal sealed class ModelPickerField : SettingField
{
    private readonly ComboBox _combo = new() { IsEditable = true, MinWidth = 200, HorizontalAlignment = HorizontalAlignment.Stretch, PlaceholderText = "选择或输入模型名" };
    private readonly Func<string> _text;
    private readonly CustomModelsField _custom;
    private readonly Button _fetch;
    private readonly Button _add;
    private readonly Button _remove;
    private readonly Button _removeAll;
    private readonly TextBox _input = new() { PlaceholderText = "添加模型名", HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly TextBlock _status;
    private readonly StackPanel _editor = new() { Spacing = 6 };
    private IReadOnlyList<string> _fetched = Array.Empty<string>();
    private bool _refreshing;

    public ModelPickerField(string key, string label, CustomModelsField custom, Func<Task> fetch) : base(key, label)
    {
        _custom = custom;
        _text = EditableCombo.Track(_combo, () => { if (!_refreshing) { RaiseEdited(); UpdateButtons(); } });
        _combo.SelectionChanged += (_, _) => { if (!_refreshing) { RaiseEdited(); UpdateButtons(); } };
        _combo.TextSubmitted += (_, _) => { RaiseEdited(); UpdateButtons(); };
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_combo, label);
        _fetch = new Button { Content = "从服务器拉取" };
        _fetch.Click += async (_, _) => await fetch();
        _remove = new Button { Content = "移出列表" };
        _remove.Click += (_, _) => { var model = Model; if (_custom.Remove(model)) SetStatus($"已移出列表：{model}"); else SetStatus("当前模型不在自定义列表里。"); };
        _removeAll = new Button { Content = "移除所有" };
        _removeAll.Click += (_, _) =>
        {
            var count = _custom.Models.Count;
            if (count == 0) { SetStatus("列表中没有可移除的模型"); return; }
            _custom.Clear();
            SetStatus($"已移除 {count} 个模型");
        };
        _add = new Button { Content = "添加" };
        _add.Click += (_, _) => AddTyped();
        _input.KeyDown += (_, e) => { if (e.Key == Windows.System.VirtualKey.Enter) { AddTyped(); e.Handled = true; } };
        _input.TextChanged += (_, _) => UpdateButtons();
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(_input, label + "：添加模型名");
        ToolTipService.SetToolTip(_remove, "把当前模型名从自定义列表移出（不影响服务器上的模型；主 API 与备用 API 共用）");
        _status = new TextBlock { Style = (Style)Application.Current.Resources["VrfMutedTextStyle"], TextWrapping = TextWrapping.Wrap, Visibility = Visibility.Collapsed };
        var buttons = new WrapPanel { HorizontalSpacing = 8, VerticalSpacing = 6, HorizontalAlignment = HorizontalAlignment.Right };
        buttons.Children.Add(_fetch);
        buttons.Children.Add(_remove);
        buttons.Children.Add(_removeAll);
        var addRow = new Grid { ColumnSpacing = 8 };
        addRow.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        addRow.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        addRow.Children.Add(_input);
        Grid.SetColumn(_add, 1);
        addRow.Children.Add(_add);
        _editor.Children.Add(_combo);
        _editor.Children.Add(buttons);
        _editor.Children.Add(addRow);
        _editor.Children.Add(_status);
        _custom.ListChanged += () => { RefreshCandidates(); UpdateButtons(); };
        UpdateButtons();
    }

    private void AddTyped()
    {
        var text = _input.Text.Trim();
        if (text.Length == 0) { SetStatus("请先输入模型名"); return; }
        if (_custom.Contains(text)) { SetStatus($"列表里已经有 {text} 了"); return; }
        if (_custom.Add(text)) { _input.Text = string.Empty; SetStatus($"已添加 {text}"); }
        else SetStatus("模型名不合规。");
    }

    public override bool Wide => true;
    public override bool Typed => true;
    public override FrameworkElement Editor => _editor;

    /// <summary>The model name as typed or chosen (trimmed).</summary>
    public string Model => (_text() ?? string.Empty).Trim();

    protected override object? Current => Model;
    public void SetText(string text) { _combo.Text = text; UpdateButtons(); }

    public override void SetEnabled(bool enabled)
    {
        _combo.IsEnabled = enabled;
        _input.IsEnabled = enabled;
        _fetch.IsEnabled = enabled;
        _enabled = enabled;
        UpdateButtons();
    }

    private bool _enabled = true;

    public override void Load(JsonElement values)
    {
        var value = values.Str(Key);
        RefreshCandidates();
        _combo.Text = value;
        Loaded = value;
        UpdateButtons();
    }

    public override void Rebase(JsonElement values) => Loaded = values.Str(Key);

    /// <summary>The label of the fetch button ("从服务器拉取", "从 Codex 获取", "从 OpenCode 获取").</summary>
    public void SetFetchLabel(string text) => _fetch.Content = text;

    /// <summary>The models the service reported; they join the box's entries.</summary>
    public void SetFetched(IReadOnlyList<string> models)
    {
        if (_fetched.SequenceEqual(models)) return;     // the host repeats the same list with every state change: do not overwrite what the box said since
        _fetched = models;
        RefreshCandidates();
        if (models.Count > 0) SetStatus($"已获取 {models.Count} 个模型；不在自定义列表里的不会被保存。");
    }

    public void SetStatus(string text)
    {
        _status.Text = text;
        _status.Visibility = text.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        UpdateButtons();
    }

    public void SetFetching(bool busy) => _fetch.IsEnabled = _enabled && !busy;

    private void RefreshCandidates()
    {
        var typed = _combo.IsLoaded ? Model : _combo.Text ?? string.Empty;
        _refreshing = true;
        _combo.Items.Clear();
        foreach (var model in _custom.Models.Concat(_fetched.Where(item => !_custom.Contains(item))).Distinct()) _combo.Items.Add(model);
        _combo.Text = typed;
        _refreshing = false;
    }

    private void UpdateButtons()
    {
        var model = Model;
        _add.IsEnabled = _enabled && _input.Text.Trim().Length > 0;
        _remove.IsEnabled = _enabled && _custom.Contains(model);
        _removeAll.IsEnabled = _enabled && _custom.Models.Count > 0;
    }
}

/// <summary>The installed Hunspell dictionaries with a tick for each one used by the spell check.</summary>
internal sealed class DictionaryField : SettingField
{
    private readonly HashSet<string> _selected = new(StringComparer.Ordinal);
    private readonly StackPanel _editor = new() { Spacing = 4 };
    private readonly TextBlock _hint = new() { TextWrapping = TextWrapping.Wrap };
    private List<string> _installed = new();

    public DictionaryField(string key, string label, string? help = null) : base(key, label, help)
    {
        _hint.Style = (Style)Application.Current.Resources["VrfMutedTextStyle"];
        _editor.Children.Add(_hint);
        _hint.Text = "未找到已安装词典，拼写检查会跳过\n请前往“工具与组件”下载 Hunspell 词典";
    }

    public override bool Wide => true;
    public override FrameworkElement Editor => _editor;
    protected override object? Current => string.Join("\n", _selected.OrderBy(item => item, StringComparer.Ordinal));

    public override void Load(JsonElement values)
    {
        _selected.Clear();
        foreach (var id in values.Strings(Key)) _selected.Add(id);
        Loaded = Current;
        Rebuild();
    }

    public override void Rebase(JsonElement values) =>
        Loaded = string.Join("\n", values.Strings(Key).Distinct().OrderBy(item => item, StringComparer.Ordinal));

    public void SetInstalled(List<string> installed)
    {
        _installed = installed;
        Rebuild();
    }

    private void Rebuild()
    {
        while (_editor.Children.Count > 1) _editor.Children.RemoveAt(1);
        if (_installed.Count == 0)
        {
            _hint.Text = "未找到已安装词典，拼写检查会跳过\n请前往“工具与组件”下载 Hunspell 词典";
            _hint.Visibility = Visibility.Visible;
            return;
        }
        _hint.Visibility = Visibility.Collapsed;
        foreach (var id in _installed.Union(_selected).OrderBy(item => item, StringComparer.Ordinal))
        {
            var box = new CheckBox { Content = _installed.Contains(id) ? id : $"{id}（未安装）", IsChecked = _selected.Contains(id) };
            var captured = id;
            box.Checked += (_, _) => { _selected.Add(captured); RaiseEdited(); };
            box.Unchecked += (_, _) => { _selected.Remove(captured); RaiseEdited(); };
            _editor.Children.Add(box);
        }
    }

    public override bool TryCollect(out object? value)
    {
        value = _selected.OrderBy(item => item, StringComparer.Ordinal).ToList();
        return Changed;
    }
}
