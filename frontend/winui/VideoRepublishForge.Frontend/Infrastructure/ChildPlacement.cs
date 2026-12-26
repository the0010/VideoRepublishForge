namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Moves a shared control by collection ownership. A WinUI element in a collapsed or
/// disconnected subtree can have no visual Parent while still belonging to a collection.
/// </summary>
internal static class ChildPlacement
{
    public static void Move<T>(T child, ICollection<T> destination, IEnumerable<ICollection<T>> owners)
    {
        if (destination.Contains(child)) return;
        foreach (var owner in owners) owner.Remove(child);
        destination.Add(child);
    }
}
