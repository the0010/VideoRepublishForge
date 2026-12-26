namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Settings are written a moment after they are changed (see <c>ProductSettingsPage.AutoSave.cs</c>). A page that writes this way registers a function here that writes
/// what is still waiting; the window calls <see cref="FlushAllAsync"/> before it closes, so a change made just before closing is not lost.
/// </summary>
internal static class PendingSaves
{
    private static readonly List<Func<Task>> Flushers = new();

    public static void Register(Func<Task> flush)
    {
        lock (Flushers) Flushers.Add(flush);
    }

    /// <summary>Writes everything that is pending; gives up waiting after <paramref name="timeout"/> (a stuck host must not keep the window open).</summary>
    public static async Task FlushAllAsync(TimeSpan timeout)
    {
        Func<Task>[] all;
        lock (Flushers) all = Flushers.ToArray();
        static async Task WriteAllAsync(Func<Task>[] flushers)
        {
            // Pages share the settings revision. Starting all flushers together makes otherwise valid writes conflict on close.
            foreach (var flush in flushers)
            {
                try { await flush(); }
                catch (Exception) { /* each page reports its failed write; still try the remaining pages */ }
            }
        }
        var running = WriteAllAsync(all);
        await Task.WhenAny(running, Task.Delay(timeout));
    }
}
