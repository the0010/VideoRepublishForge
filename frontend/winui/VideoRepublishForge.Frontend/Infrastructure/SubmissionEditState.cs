namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>Tokens for the currently visible form and the user's latest selection intent.</summary>
internal sealed class SubmissionEditState
{
    public long EditVersion { get; private set; }
    public long SelectionVersion { get; private set; }
    public string? SelectionTarget { get; private set; }
    public bool AllowsBackgroundRefresh => SelectionTarget is null;
    public void Edited() => EditVersion++;
    public long Selected(string? target = null, string? current = null)
    {
        SelectionTarget = target == current ? null : target;
        return ++SelectionVersion;
    }
    public string? SelectionForRefresh(string? current) => SelectionTarget ?? current;
    public void FinishSelection(long selection)
    {
        if (IsLatestSelection(selection)) SelectionTarget = null;
    }
    public bool IsLatestSelection(long selection) => selection == SelectionVersion;
    public bool CanApply(string? requestId, string? currentId, long editVersion) =>
        requestId == currentId && editVersion == EditVersion;
    public bool CanSwitch(long selection, bool saved) => saved && IsLatestSelection(selection);
    public static T MergeField<T>(T submitted, T current, T host) =>
        EqualityComparer<T>.Default.Equals(submitted, current) ? host : current;
}
