using System.Collections.ObjectModel;
using System.Collections.Specialized;
using System.Text;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.ViewModels;

/// <summary>One row of a term table draft: what the user sees and edits (two-way bound by the table view).</summary>
public sealed class TermDraftRow : ObservableBase
{
    private string _source = string.Empty;
    private string _target = string.Empty;
    private bool _enable = true;
    private int _number;
    private string _mark = string.Empty;
    private string _warning = string.Empty;
    private bool _locked;

    public string Source { get => _source; set => Set(ref _source, value ?? string.Empty); }
    public string Target { get => _target; set => Set(ref _target, value ?? string.Empty); }
    public bool Enable { get => _enable; set => Set(ref _enable, value); }

    /// <summary>1-based position in the whole table (for a replacement table this is the order in which the rules run).</summary>
    public int Number { get => _number; internal set { if (Set(ref _number, value)) Raise(nameof(NumberText)); } }
    public string NumberText => _number.ToString();

    /// <summary>"⚠ 原文与第 2、5 行重复" when another row has the same source (trim + NFC + case fold), else empty.</summary>
    public string Mark { get => _mark; internal set { if (Set(ref _mark, value)) RaiseNote(); } }

    /// <summary>The Q4 inline warning of a replacement row without a target, else empty. It never blocks saving.</summary>
    public string Warning { get => _warning; internal set { if (Set(ref _warning, value)) RaiseNote(); } }

    public string Note => string.Join("　", new[] { _mark, _warning }.Where(text => text.Length > 0));
    public bool HasNote => Note.Length > 0;

    /// <summary>
    /// True while the table cannot be edited (a translation is running, or the saved table could not be read completely). The cells then
    /// show their text read-only; the rows can still be scrolled, selected and copied.
    /// </summary>
    public bool Locked { get => _locked; internal set { if (Set(ref _locked, value)) Raise(nameof(IsEditable)); } }
    public bool IsEditable => !_locked;

    /// <summary>The conflict key of <see cref="Source"/>, cached by the table.</summary>
    internal string Key { get; set; } = string.Empty;

    private void RaiseNote()
    {
        Raise(nameof(Note));
        Raise(nameof(HasNote));
    }
}

/// <summary>An observable list that can be replaced in one step (one Reset instead of thousands of Add notifications).</summary>
public sealed class BulkObservableCollection<T> : ObservableCollection<T>
{
    public void ReplaceAll(IEnumerable<T> items)
    {
        Items.Clear();
        foreach (var item in items) Items.Add(item);
        OnPropertyChanged(new System.ComponentModel.PropertyChangedEventArgs(nameof(Count)));
        OnPropertyChanged(new System.ComponentModel.PropertyChangedEventArgs("Item[]"));
        OnCollectionChanged(new NotifyCollectionChangedEventArgs(NotifyCollectionChangedAction.Reset));
    }
}

/// <summary>
/// One term table (replacement rules or proper nouns) as a DRAFT the user edits in place, with no WinUI types so the unit tests
/// compile it. The host owns the saved table; this holds the copy being edited: rows are added, removed, moved, imported and
/// searched here, <see cref="Dirty"/> says the draft differs from what was loaded, and <see cref="Payload"/> is what "确定" sends in
/// one host transaction. Nothing is saved or dropped silently: rows with the same source stay as written and are only marked.
/// <list type="bullet">
/// <item>The visible list (<see cref="Visible"/>) is the whole draft filtered by the search text. There are no pages: the view virtualizes.</item>
/// <item>A replacement table is ordered (its order is the order the rules run) and may be moved; a proper-noun table is not.</item>
/// <item>Q4: an empty target in a replacement table gets an inline warning on the row (the replacement would delete the matched text); the draft can still be saved. The check panel's add form is where an empty target is blocked.</item>
/// </list>
/// </summary>
public sealed class TermDraftTable
{
    private readonly List<TermDraftRow> _all = new();
    private bool _suppress;
    private string _query = string.Empty;

    public TermDraftTable(string name, bool ordered, bool warnEmptyTarget)
    {
        Name = name;
        Ordered = ordered;
        WarnEmptyTarget = warnEmptyTarget;
    }

    public string Name { get; }
    public bool Ordered { get; }
    public bool WarnEmptyTarget { get; }
    public BulkObservableCollection<TermDraftRow> Visible { get; } = new();
    public IReadOnlyList<TermDraftRow> All => _all;
    public bool Dirty { get; private set; }

    /// <summary>Editing is switched off (see <see cref="TermDraftRow.Locked"/>). The table view and the page check it before they call the editing methods below.</summary>
    public bool Locked { get; private set; }

    /// <summary>Locks or unlocks every row; new rows follow.</summary>
    public void SetLocked(bool locked)
    {
        Locked = locked;
        foreach (var row in _all) row.Locked = locked;
        Changed?.Invoke();
    }

    /// <summary>The digest of the saved table the draft started from; the host refuses a save when the table changed meanwhile.</summary>
    public string BaseDigest { get; private set; } = string.Empty;

    /// <summary>Raised after any change of the draft or of what is derived from it (counts, marks, dirty).</summary>
    public event Action? Changed;

    public int Count => _all.Count;
    public int Matched => Visible.Count;

    public string Query
    {
        get => _query;
        set
        {
            var text = (value ?? string.Empty).Trim();
            if (text == _query) return;
            _query = text;
            ApplyFilter();
            Changed?.Invoke();
        }
    }

    public bool Searching => _query.Length > 0;

    /// <summary>True when every row is enabled, false when none is, null when mixed (the state of the "启用" column header).</summary>
    public bool? AllEnabled
    {
        get
        {
            if (_all.Count == 0) return true;
            var enabled = _all.Count(row => row.Enable);
            return enabled == _all.Count ? true : enabled == 0 ? false : null;
        }
    }

    // ---- loading ----------------------------------------------------------------------------------------------------------

    /// <summary>Replaces the draft by saved rows. The draft is clean afterwards.</summary>
    public void Load(IEnumerable<(string Source, string Target, bool Enable)> rows, string digest)
    {
        Replace(rows);
        BaseDigest = digest;
        Dirty = false;
        Changed?.Invoke();
    }

    private void Replace(IEnumerable<(string Source, string Target, bool Enable)> rows)
    {
        _suppress = true;
        try
        {
            foreach (var old in _all) old.PropertyChanged -= OnRowChanged;
            _all.Clear();
            foreach (var (source, target, enable) in rows) _all.Add(NewRow(source, target, enable));
        }
        finally { _suppress = false; }
        Renumber();
        Reconcile();
        ApplyFilter();
    }

    private TermDraftRow NewRow(string source, string target, bool enable)
    {
        var row = new TermDraftRow { Source = source, Target = target, Enable = enable, Locked = Locked };
        row.Key = RuleKey(source);
        row.PropertyChanged += OnRowChanged;
        return row;
    }

    // ---- editing ----------------------------------------------------------------------------------------------------------

    /// <summary>Adds an empty enabled row at the end. The search text is cleared so the new row is visible.</summary>
    public TermDraftRow AddRow()
    {
        var row = NewRow(string.Empty, string.Empty, true);
        _all.Add(row);
        _query = string.Empty;
        Renumber();
        Reconcile();
        ApplyFilter();
        MarkDirty();
        return row;
    }

    /// <summary>Removes the rows from the draft (nothing is saved until "确定"). Returns how many were removed.</summary>
    public int Remove(IEnumerable<TermDraftRow> rows)
    {
        var doomed = rows.Where(row => _all.Contains(row)).Distinct().ToList();
        foreach (var row in doomed)
        {
            row.PropertyChanged -= OnRowChanged;
            _all.Remove(row);
        }
        if (doomed.Count == 0) return 0;
        Renumber();
        Reconcile();
        ApplyFilter();
        MarkDirty();
        return doomed.Count;
    }

    /// <summary>
    /// Moves a row one place up (-1) or down (+1). Only a replacement table is ordered, and only while the whole table is shown (a search
    /// hides rows, so "one place" would be ambiguous). Returns null when it moved, or the reason it did not.
    /// </summary>
    public string? Move(TermDraftRow row, int delta)
    {
        if (!Ordered) return "专有名词表没有顺序，不能移动。";
        if (Searching) return "搜索时不能移动行，请先清空搜索框。";
        var index = _all.IndexOf(row);
        if (index < 0) return "这一行已不在表中。";
        var target = index + delta;
        if (target < 0 || target >= _all.Count) return null;
        (_all[index], _all[target]) = (_all[target], _all[index]);
        Renumber();
        Reconcile();
        ApplyFilter();
        MarkDirty();
        return null;
    }

    public void SetAllEnabled(bool enable)
    {
        if (_all.Count == 0) return;
        _suppress = true;
        try { foreach (var row in _all) row.Enable = enable; }
        finally { _suppress = false; }
        MarkDirty();
    }

    /// <summary>Replaces the whole draft by imported rows (the user can still discard it).</summary>
    public int ImportReplace(IReadOnlyList<(string Source, string Target, bool Enable)> rows)
    {
        _query = string.Empty;
        Replace(rows);
        MarkDirty();
        return rows.Count;
    }

    /// <summary>Adds imported rows whose source is not in the draft yet; returns (added, skipped as duplicates).</summary>
    public (int Added, int Skipped) ImportAppend(IReadOnlyList<(string Source, string Target, bool Enable)> rows)
    {
        var known = _all.Select(row => RuleKey(row.Source)).ToHashSet();
        var added = 0;
        var skipped = 0;
        foreach (var (source, target, enable) in rows)
        {
            if (!known.Add(RuleKey(source))) { skipped++; continue; }
            _all.Add(NewRow(source, target, enable));
            added++;
        }
        _query = string.Empty;
        Renumber();
        Reconcile();
        ApplyFilter();
        MarkDirty();
        return (added, skipped);
    }

    // ---- derived state ------------------------------------------------------------------------------------------------------

    /// <summary>Index (in the whole draft) of the first row whose source is empty, or -1. A table with such a row cannot be saved.</summary>
    public int FirstEmptySource()
    {
        for (var i = 0; i < _all.Count; i++)
            if (_all[i].Source.Trim().Length == 0) return i;
        return -1;
    }

    /// <summary>Rows whose source repeats another row (count of rows, count of groups).</summary>
    public (int Rows, int Groups) Conflicts { get; private set; }

    /// <summary>The line above the table when sources repeat, else empty.</summary>
    public string ConflictSummary =>
        Conflicts.Rows == 0 ? string.Empty
        : $"⚠ 有 {Conflicts.Rows} 条记录的原文重复（涉及 {Conflicts.Groups} 组）。重复条目会原样保留，不会自动合并或丢弃，请自行删除或改写多余的条目。";

    /// <summary>What "确定" sends: trimmed sources and targets in table order.</summary>
    public IReadOnlyList<(string Source, string Target, bool Enable)> Payload() =>
        _all.Select(row => (row.Source.Trim(), row.Target.Trim(), row.Enable)).ToList();

    /// <summary>"共 1,000 条，匹配 12 条" (the second part only while searching).</summary>
    public string CountText => Searching ? $"共 {_all.Count:N0} 条，匹配 {Matched:N0} 条" : $"共 {_all.Count:N0} 条";

    // ---- the conflict key ---------------------------------------------------------------------------------------------------

    /// <summary>
    /// The duplicate key of a source: trim, Unicode NFC, then case folding, exactly like the host's <c>core.terms.matching.rule_key</c>
    /// (<c>normalize(value.strip()).casefold()</c>). .NET has no full case fold, so the characters whose fold is not their lower case
    /// are listed here; the unit tests compare a table of results taken from Python.
    /// </summary>
    public static string RuleKey(string? value)
    {
        var text = (value ?? string.Empty).Trim().Normalize(NormalizationForm.FormC);
        var builder = new StringBuilder(text.Length);
        foreach (var ch in text)
        {
            switch (ch)
            {
                case 'ß': case 'ẞ': builder.Append("ss"); break;
                case 'İ': builder.Append("i̇"); break;
                case 'ς': builder.Append('σ'); break;
                case 'ſ': builder.Append('s'); break;
                case 'ŉ': builder.Append("ʼn"); break;
                case 'ǰ': builder.Append("ǰ"); break;
                case 'ﬀ': builder.Append("ff"); break;
                case 'ﬁ': builder.Append("fi"); break;
                case 'ﬂ': builder.Append("fl"); break;
                case 'ﬃ': builder.Append("ffi"); break;
                case 'ﬄ': builder.Append("ffl"); break;
                case 'ﬅ': case 'ﬆ': builder.Append("st"); break;
                default: builder.Append(char.ToLowerInvariant(ch)); break;
            }
        }
        return builder.ToString();
    }

    // ---- internals ----------------------------------------------------------------------------------------------------------

    private void OnRowChanged(object? sender, System.ComponentModel.PropertyChangedEventArgs e)
    {
        if (_suppress || sender is not TermDraftRow row) return;
        switch (e.PropertyName)
        {
            case nameof(TermDraftRow.Source):
                row.Key = RuleKey(row.Source);
                Reconcile();
                MarkDirty();
                break;
            case nameof(TermDraftRow.Target):
                SetWarning(row);
                MarkDirty();
                break;
            case nameof(TermDraftRow.Enable):
                MarkDirty();
                break;
        }
    }

    private void MarkDirty()
    {
        Dirty = true;
        Changed?.Invoke();
    }

    private void Renumber()
    {
        for (var i = 0; i < _all.Count; i++) _all[i].Number = i + 1;
    }

    /// <summary>Recomputes the duplicate marks and the empty-target warnings of every row.</summary>
    private void Reconcile()
    {
        var groups = _all.Where(row => row.Source.Trim().Length > 0).GroupBy(row => row.Key).Where(group => group.Count() > 1).ToList();
        var marks = new Dictionary<TermDraftRow, string>();
        foreach (var group in groups)
            foreach (var member in group)
                marks[member] = "⚠ 原文与第 " + string.Join("、", group.Where(other => other != member).Select(other => other.Number).Take(6)) + " 行重复";
        _suppress = true;
        try
        {
            foreach (var row in _all)
            {
                row.Mark = marks.GetValueOrDefault(row, string.Empty);
                SetWarning(row);
            }
        }
        finally { _suppress = false; }
        Conflicts = (marks.Count, groups.Count);
    }

    private void SetWarning(TermDraftRow row) =>
        row.Warning = WarnEmptyTarget && row.Source.Trim().Length > 0 && row.Target.Trim().Length == 0
            ? "⚠ 目标为空：命中的文本会被直接删除" : string.Empty;

    private void ApplyFilter()
    {
        var wanted = _query.Length == 0
            ? _all
            : _all.Where(row => row.Source.Contains(_query, StringComparison.OrdinalIgnoreCase) || row.Target.Contains(_query, StringComparison.OrdinalIgnoreCase)).ToList();
        Visible.ReplaceAll(wanted);
    }
}
