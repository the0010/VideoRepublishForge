using System.Text.Json;
using VideoRepublishForge.Contracts;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Small helper for pages other than the settings page that need to read or change a host setting
/// (export folder, export switches, dictionary selection). The host validates and saves the complete settings
/// structure in one transaction; this only fetches the current revision, sends the change and returns the
/// host's answer. Nothing is cached here.
/// </summary>
internal static class HostSettings
{
    /// <summary>
    /// Raised (on the calling thread) after a page other than the settings page saved settings: the saved view and its new revision. The settings page
    /// follows it, so the theme switch in the navigation does not leave it with an old revision or an old theme.
    /// </summary>
    public static event Action<JsonElement, long>? Saved;

    public static async Task<JsonElement> GetAsync() => (await App.Bridge!.RequestAsync("settings.get", new { })).Obj("settings").Clone();

    /// <summary>Sends <paramref name="changes"/> with the latest revision; returns the saved settings view.</summary>
    public static async Task<JsonElement> UpdateAsync(IDictionary<string, object?> changes)
    {
        var current = await App.Bridge!.RequestAsync("settings.get", new { });
        var saved = await App.Bridge.RequestAsync("settings.update",
            new { expected_revision = current.Int("revision"), changes }, mutation: true);
        var view = saved.Obj("settings").Clone();
        if (App.MainWindow is { } window)
        {
            // Appearance and preview values apply at once, whichever page saved them.
            Appearance.Apply(window, view);
        }
        Saved?.Invoke(view, saved.Int("revision"));
        return view;
    }
}
