using System.Collections.ObjectModel;
using VideoRepublishForge.Contracts;

namespace VideoRepublishForge.Frontend.ViewModels;

public enum SubtitleFilter
{
    All,
    EmptyTranslation,
    InvalidTimeCode,
}

public sealed record OperationResult(bool Ok, string Message);

public sealed record IncomingItem(SubtitleRowViewModel Row, int ExpectedRevision, string Text, long Generation);

/// <summary>
/// The prototype's in-memory document: rows, filter, undo/redo and simulated incremental
/// translation. It stands in for the Python-owned document of the real design (plan 4.4):
/// edits carry the row revision, stale automatic results are rejected, structural edits are
/// transactions with undo. No file or configuration access.
/// </summary>
public sealed class SubtitleDocumentSession
{
    public const int MaxUndoDepth = 200;

    private sealed record UndoEntry(string Label, Action Undo, Action Redo);

    private readonly List<SubtitleRowViewModel> _all = new();
    private readonly List<UndoEntry> _undo = new();
    private readonly List<UndoEntry> _redo = new();
    private readonly HashSet<long> _pendingIncoming = new();
    private readonly HashSet<SubtitleRowViewModel> _members = new();
    private long _incomingGeneration;
    private int _incomingCursor;
    private SubtitleFilter _filter = SubtitleFilter.All;

    public ObservableCollection<SubtitleRowViewModel> Visible { get; private set; } = new();

    public int TotalCount => _all.Count;

    public int UndoCount => _undo.Count;

    public int RedoCount => _redo.Count;

    public int IncomingApplied { get; private set; }

    public int IncomingRejected { get; private set; }

    /// <summary>Raised when the Visible collection instance was replaced (rebind the list).</summary>
    public event EventHandler? VisibleReplaced;

    /// <summary>Raised after any change that affects counts or command availability.</summary>
    public event EventHandler? Changed;

    public SubtitleFilter Filter
    {
        get => _filter;
        set
        {
            if (_filter == value)
            {
                return;
            }

            _filter = value;
            ApplyFilter();
        }
    }

    public void Load(IReadOnlyList<SubtitleRow> rows)
    {
        _all.Clear();
        _members.Clear();
        _undo.Clear();
        _redo.Clear();
        _pendingIncoming.Clear();
        _incomingCursor = 0;
        _incomingGeneration++;
        IncomingApplied = 0;
        IncomingRejected = 0;
        _filter = SubtitleFilter.All;

        _all.Capacity = rows.Count;
        foreach (var row in rows)
        {
            var item = new SubtitleRowViewModel(row) { Owner = this };
            _all.Add(item);
            _members.Add(item);
        }

        ApplyFilter();
    }

    // ---- Editing ----------------------------------------------------------------------------

    /// <summary>Commits the pending draft of one row as an undoable edit.</summary>
    public bool CommitDraft(SubtitleRowViewModel row)
    {
        if (!_members.Contains(row) || !row.HasDraft)
        {
            return false;
        }

        var oldText = row.Translation;
        var oldMachine = row.IsMachineTranslated;
        var newText = row.Draft ?? string.Empty;
        row.SetTranslation(newText, machineTranslated: false);

        Push(new UndoEntry(
            $"编辑第 {row.Number} 行译文",
            () => row.SetTranslation(oldText, oldMachine),
            () => row.SetTranslation(newText, false)));
        RaiseChanged();
        return true;
    }

    public int CommitAllDrafts()
    {
        var count = 0;
        foreach (var row in _all)
        {
            if (row.HasDraft && CommitDraft(row))
            {
                count++;
            }
        }

        return count;
    }

    public OperationResult FillTranslations(
        IReadOnlyList<SubtitleRowViewModel> selection,
        IReadOnlyList<string> lines)
    {
        CommitAllDrafts();
        if (lines.Count == 0)
        {
            return new OperationResult(false, "剪贴板没有可用文本");
        }

        var ordered = OrderByVisible(selection);
        if (ordered.Count == 0)
        {
            return new OperationResult(false, "请先选中至少一行");
        }

        List<SubtitleRowViewModel> targets;
        if (ordered.Count >= 2)
        {
            targets = ordered.Take(lines.Count).ToList();
        }
        else
        {
            var start = Visible.IndexOf(ordered[0]);
            targets = Visible.Skip(start).Take(lines.Count).ToList();
        }

        var before = targets.Select(r => (r.Translation, r.IsMachineTranslated)).ToList();
        var after = targets.Select((_, i) => lines[i]).ToList();

        void Apply(IReadOnlyList<string> texts)
        {
            for (var i = 0; i < targets.Count; i++)
            {
                targets[i].SetTranslation(texts[i], false);
            }
        }

        Apply(after);
        Push(new UndoEntry(
            $"批量填充 {targets.Count} 行译文",
            () =>
            {
                for (var i = 0; i < targets.Count; i++)
                {
                    targets[i].SetTranslation(before[i].Translation, before[i].IsMachineTranslated);
                }
            },
            () => Apply(after)));
        RaiseChanged();
        return new OperationResult(true, $"已填充 {targets.Count} 行译文（可撤销）");
    }

    // ---- Structural edits (transactions) ------------------------------------------------------

    public OperationResult DeleteRows(IReadOnlyList<SubtitleRowViewModel> selection)
    {
        CommitAllDrafts();
        if (selection.Count == 0)
        {
            return new OperationResult(false, "请先选中要删除的行");
        }

        var set = new HashSet<SubtitleRowViewModel>(selection);
        var removed = new List<(int Index, SubtitleRowViewModel Row)>();
        for (var i = 0; i < _all.Count; i++)
        {
            if (set.Contains(_all[i]))
            {
                removed.Add((i, _all[i]));
            }
        }

        if (removed.Count == 0)
        {
            return new OperationResult(false, "选中的行已不存在");
        }

        void Remove()
        {
            _all.RemoveAll(set.Contains);
            AfterStructureChanged();
        }

        Remove();
        Push(new UndoEntry(
            $"删除 {removed.Count} 行",
            () =>
            {
                foreach (var (index, row) in removed)
                {
                    _all.Insert(index, row);
                }

                AfterStructureChanged();
            },
            Remove));
        RaiseChanged();
        return new OperationResult(true, $"已删除 {removed.Count} 行（可撤销）");
    }

    public OperationResult MergeRows(IReadOnlyList<SubtitleRowViewModel> selection)
    {
        CommitAllDrafts();
        if (selection.Count < 2)
        {
            return new OperationResult(false, "合并至少需要选中 2 行");
        }

        var set = new HashSet<SubtitleRowViewModel>(selection);
        var indices = new List<int>();
        for (var i = 0; i < _all.Count; i++)
        {
            if (set.Contains(_all[i]))
            {
                indices.Add(i);
            }
        }

        if (indices.Count < 2)
        {
            return new OperationResult(false, "选中的行已不存在");
        }

        if (indices[^1] - indices[0] != indices.Count - 1)
        {
            return new OperationResult(false, "只能合并连续的行（筛选视图下请先取消筛选）");
        }

        var first = _all[indices[0]];
        var group = _all.GetRange(indices[0], indices.Count);
        var removed = group.Skip(1).ToList();
        var before = first.Capture();
        var mergedSource = string.Join("\n", group.Select(r => r.Source).Where(s => s.Length > 0));
        var mergedTranslation = string.Join("\n", group.Select(r => r.Translation).Where(s => s.Length > 0));
        var mergedEnd = group[^1].EndMs;
        var insertAt = indices[0] + 1;

        void Merge()
        {
            first.ApplyMerged(mergedEnd, mergedSource, mergedTranslation);
            _all.RemoveRange(insertAt, removed.Count);
            AfterStructureChanged();
        }

        Merge();
        Push(new UndoEntry(
            $"合并 {group.Count} 行",
            () =>
            {
                first.Restore(before);
                _all.InsertRange(insertAt, removed);
                AfterStructureChanged();
            },
            Merge));
        RaiseChanged();
        return new OperationResult(true, $"已合并 {group.Count} 行（可撤销）");
    }

    // ---- Undo / redo ------------------------------------------------------------------------

    public string? Undo()
    {
        CommitAllDrafts();
        if (_undo.Count == 0)
        {
            return null;
        }

        var entry = _undo[^1];
        _undo.RemoveAt(_undo.Count - 1);
        entry.Undo();
        _redo.Add(entry);
        RaiseChanged();
        return entry.Label;
    }

    public string? Redo()
    {
        if (_redo.Count == 0)
        {
            return null;
        }

        var entry = _redo[^1];
        _redo.RemoveAt(_redo.Count - 1);
        entry.Redo();
        _undo.Add(entry);
        RaiseChanged();
        return entry.Label;
    }

    // ---- Locate -----------------------------------------------------------------------------

    public SubtitleRowViewModel? FindNext(string query, SubtitleRowViewModel? after)
    {
        if (string.IsNullOrEmpty(query) || Visible.Count == 0)
        {
            return null;
        }

        var start = after is null ? 0 : Visible.IndexOf(after) + 1;
        for (var offset = 0; offset < Visible.Count; offset++)
        {
            var row = Visible[(start + offset) % Visible.Count];
            if (row.Source.Contains(query, StringComparison.OrdinalIgnoreCase)
                || row.DisplayTranslation.Contains(query, StringComparison.OrdinalIgnoreCase))
            {
                return row;
            }
        }

        return null;
    }

    public SubtitleRowViewModel? FindByNumber(int number)
    {
        foreach (var row in Visible)
        {
            if (row.Number == number)
            {
                return row;
            }
        }

        return null;
    }

    // ---- Simulated incremental translation (plan 4.4 item 4) --------------------------------

    public bool IncomingExhausted => _incomingCursor >= _all.Count && _pendingIncoming.Count == 0;

    /// <summary>Picks untranslated rows and records their revisions, as a request would.</summary>
    public IReadOnlyList<IncomingItem> PrepareIncomingBatch(int max)
    {
        var batch = new List<IncomingItem>();
        while (batch.Count < max && _incomingCursor < _all.Count)
        {
            var row = _all[_incomingCursor++];
            if (row.Translation.Length != 0 || !_pendingIncoming.Add(row.Id))
            {
                continue;
            }

            batch.Add(new IncomingItem(
                row,
                row.Revision,
                $"（自动译文）第 {row.Number} 行的模拟机器翻译结果。",
                _incomingGeneration));
        }

        return batch;
    }

    /// <summary>Applies results that "arrive later"; rows edited meanwhile reject them.</summary>
    public (int Applied, int Rejected) ApplyIncomingBatch(IReadOnlyList<IncomingItem> batch)
    {
        var applied = 0;
        var rejected = 0;
        foreach (var item in batch)
        {
            if (item.Generation == _incomingGeneration && _members.Contains(item.Row)
                && _pendingIncoming.Remove(item.Row.Id)
                && item.Row.TryApplyIncoming(item.Text, item.ExpectedRevision))
            {
                applied++;
            }
            else
            {
                rejected++;
            }
        }

        IncomingApplied += applied;
        IncomingRejected += rejected;
        RaiseChanged();
        return (applied, rejected);
    }

    public void ResetIncomingCursor()
    {
        _incomingCursor = 0;
        _pendingIncoming.Clear();
        _incomingGeneration++;
    }

    // ---- Internals --------------------------------------------------------------------------

    private List<SubtitleRowViewModel> OrderByVisible(IReadOnlyList<SubtitleRowViewModel> selection)
    {
        var set = new HashSet<SubtitleRowViewModel>(selection);
        var ordered = new List<SubtitleRowViewModel>(set.Count);
        foreach (var row in Visible)
        {
            if (set.Contains(row))
            {
                ordered.Add(row);
            }
        }

        return ordered;
    }

    private void Push(UndoEntry entry)
    {
        _redo.Clear();
        _undo.Add(entry);
        if (_undo.Count > MaxUndoDepth)
        {
            _undo.RemoveAt(0);
        }
    }

    private void AfterStructureChanged()
    {
        _members.Clear();
        _members.UnionWith(_all);
        for (var i = 0; i < _all.Count; i++)
        {
            _all[i].Number = i + 1;
        }

        ResetIncomingCursor();
        ApplyFilter();
    }

    private void ApplyFilter()
    {
        IEnumerable<SubtitleRowViewModel> rows = _filter switch
        {
            SubtitleFilter.EmptyTranslation => _all.Where(r => r.DisplayTranslation.Length == 0),
            SubtitleFilter.InvalidTimeCode => _all.Where(r => r.IsTimeCodeInvalid),
            _ => _all,
        };

        Visible = new ObservableCollection<SubtitleRowViewModel>(rows);
        VisibleReplaced?.Invoke(this, EventArgs.Empty);
        RaiseChanged();
    }

    private void RaiseChanged()
    {
        // Keep the same collection and unaffected items: content updates must not rebind the list
        // or discard another row's focused editor/selection merely to maintain a filter.
        if (_filter != SubtitleFilter.All)
        {
            var desired = _all.Where(row => _filter switch
            {
                SubtitleFilter.EmptyTranslation => row.HasDraft || row.IsCompositionActive || row.Translation.Length == 0,
                SubtitleFilter.InvalidTimeCode => row.IsTimeCodeInvalid,
                _ => true,
            }).ToList();
            var wanted = new HashSet<SubtitleRowViewModel>(desired);
            for (var index = Visible.Count - 1; index >= 0; index--)
                if (!wanted.Contains(Visible[index])) Visible.RemoveAt(index);
            for (var index = 0; index < desired.Count; index++)
                if (index >= Visible.Count || !ReferenceEquals(Visible[index], desired[index]))
                    Visible.Insert(index, desired[index]);
        }
        Changed?.Invoke(this, EventArgs.Empty);
    }
}
