using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Settings take effect at once, as in Qt: there is no save bar. A choice, a switch or a number is written about 150 ms after the change, a typed value 800 ms after the
/// last key (and at once when the box loses the focus, see <see cref="SettingField.Typed"/>), a typed key when the key box is left. Every write is the host's complete
/// settings transaction: the page sends only the values the user changed, the host merges them into the complete, normalized structure and writes all of it - nothing
/// is ever overwritten by a part. Writes never overlap (a second one waits for the first), the controls stay usable while one runs, and an edit made while a write runs
/// is neither lost nor overwritten by the answer (the answer only refreshes what was not touched again). A value the host refuses stays in its box, with the reason in a notice;
/// the next edit, leaving the page or closing the window tries again.
/// </summary>
public sealed partial class ProductSettingsPage
{
    private const int ChoiceDelayMs = 150;
    private const int TypedDelayMs = 800;

    private Microsoft.UI.Dispatching.DispatcherQueueTimer? _saveTimer;
    private Microsoft.UI.Dispatching.DispatcherQueueTimer? _savedTextTimer;
    private Task<bool>? _savingTask;
    private bool _saving;

    private void OnFieldEdited(SettingField field)
    {
        if (_loading || !_loaded) return;
        UpdateCheckButtons();
        ScheduleSave(field.Typed ? TypedDelayMs : ChoiceDelayMs);
    }

    private void OnSecretEdited() => UpdateCheckButtons();

    private void OnSecretCommitted()
    {
        if (_loading || !_loaded) return;
        ScheduleSave(ChoiceDelayMs);
    }

    private void ScheduleSave(int delayMs)
    {
        _saveTimer ??= DispatcherQueue.CreateTimer();
        _saveTimer.Stop();
        _saveTimer.IsRepeating = false;
        _saveTimer.Interval = TimeSpan.FromMilliseconds(delayMs);
        _saveTimer.Tick -= OnSaveTick;
        _saveTimer.Tick += OnSaveTick;
        _saveTimer.Start();
    }

    private async void OnSaveTick(Microsoft.UI.Dispatching.DispatcherQueueTimer sender, object args)
    {
        sender.Stop();
        await SaveAsync();
    }

    /// <summary>True while a changed value has not been written (or a write is running).</summary>
    public bool HasPendingSave => _saving || UnsavedCount() > 0;

    /// <summary>Writes what is pending now (leaving the page, closing the window, a connection check).</summary>
    public async Task FlushAsync()
    {
        _saveTimer?.Stop();
        if (_loaded && UnsavedCount() > 0) await SaveAsync();
        else if (_savingTask is { IsCompleted: false } running) await running;
    }

    private async Task LeaveAsync()
    {
        await FlushAsync();
        // The window shows the saved appearance again (what was just written, or - if the host refused - the old one).
        EndAppearancePreview();
    }

    /// <summary>The "保存设置" button of the speech routes (Qt has it in the content header): writes the speech parameters now.</summary>
    private async Task SaveSpeechNowAsync()
    {
        await FlushAsync();
        if (App.MainWindow is { } window) await window.SharedPage<SpeechPage>().SaveNowAsync();
    }

    /// <summary>Writes every changed setting and API value (and key). Returns whether everything the user changed is written.</summary>
    private async Task<bool> SaveAsync()
    {
        while (_savingTask is { IsCompleted: false } running) await running;
        var task = SaveCoreAsync();
        _savingTask = task;
        return await task;
    }

    private async Task<bool> SaveCoreAsync()
    {
        if (!_loaded || App.Bridge is not { IsConnected: true }) return false;
        var settingChanges = new Dictionary<string, object?>();
        foreach (var field in _settingFields)
            if (field.TryCollect(out var value)) settingChanges[field.Key] = value;
        var apiChanges = new Dictionary<string, object?>();
        foreach (var field in _apiFields)
            if (field.TryCollect(out var value)) apiChanges[field.Key] = value;
        var secrets = new Dictionary<string, object?>();
        var clear = new List<string>();
        foreach (var secret in new[] { _apiKey, _backupKey })
        {
            if (secret.HasNewSecret) secrets[secret.Key] = secret.NewSecret;
            else if (secret.ClearRequested) clear.Add(secret.Key);
        }
        if (settingChanges.Count == 0 && apiChanges.Count == 0 && secrets.Count == 0 && clear.Count == 0) return true;

        _saving = true;
        var again = false;
        _working.IsActive = true;
        _working.Visibility = Visibility.Visible;
        _workingText.Text = "正在保存…";
        var ok = false;
        try
        {
            if (settingChanges.Count > 0)
            {
                var result = await UpdateWithRevisionAsync("settings.update", "settings.get", () => _settingsRevision, revision => _settingsRevision = revision,
                    revision => new { expected_revision = revision, changes = settingChanges });
                _settingsRevision = result.Int("revision");
                var actual = result.Obj("settings");
                _loading = true;
                try
                {
                    foreach (var field in _settingFields) again |= AutoWrite.After(field, settingChanges, actual);
                    PrototypeSettings.ReduceMotion = actual.Bool("reduce_motion");
                }
                finally { _loading = false; }
                _lastSettings = actual.Clone();
                if (App.MainWindow is { } appearanceWindow) Appearance.Apply(appearanceWindow, actual);
                RememberSavedAppearance(actual);
                DetectScheme();
                var theme = actual.Str("theme");
                App.MainWindow?.ApplyTheme(theme switch { "dark" => ElementTheme.Dark, "auto" => ElementTheme.Default, _ => ElementTheme.Light });
            }
            if (apiChanges.Count > 0 || secrets.Count > 0 || clear.Count > 0)
            {
                var result = await UpdateWithRevisionAsync("api.update", "api.get", () => _apiRevision, revision => _apiRevision = revision,
                    revision => new { expected_revision = revision, changes = apiChanges, secrets, clear_secrets = clear });
                _apiRevision = result.Int("revision");
                var config = result.Obj("config");
                var secretView = result.Obj("secrets");
                _loading = true;
                try
                {
                    foreach (var field in _apiFields) again |= AutoWrite.After(field, apiChanges, config);
                    _apiKey.Rebase(secretView, secrets.TryGetValue(_apiKey.Key, out var main) ? (string)main! : string.Empty);
                    _backupKey.Rebase(secretView, secrets.TryGetValue(_backupKey.Key, out var backup) ? (string)backup! : string.Empty);
                }
                finally { _loading = false; }
                _lastConfig = config.Clone();
                UpdateEffortChoices();
            }
            App.MainWindow?.Notifier.Dismiss("settings.error");
            ok = true;
        }
        catch (Exception ex)
        {
            _loading = false;
            PageKit.Notify("settings.error", $"设置未能保存：{HostUi.Describe(ex)} 你的修改仍保留在页面上，下一次修改或离开本页时会重试。", InfoBarSeverity.Error);
        }
        finally
        {
            _saving = false;
            _working.IsActive = false;
            _working.Visibility = Visibility.Collapsed;
            _workingText.Text = ok ? "已保存" : string.Empty;
            if (ok) ClearSavedTextLater();
            UpdateCheckButtons();
        }
        // Something was changed again while the write ran: write that too.
        if (ok && (again || _apiKey.Changed || _backupKey.Changed)) ScheduleSave(ChoiceDelayMs);
        return ok;
    }

    /// <summary>
    /// Sends an update with the revision this page knows. Other pages also write settings (the speech page, the terms page), so the revision can have moved on: the page then
    /// asks the host for the current one (only the number - nothing in the boxes changes) and sends the same change once more.
    /// </summary>
    private static async Task<JsonElement> UpdateWithRevisionAsync(string method, string getMethod, Func<long> revision, Action<long> remember, Func<long, object> payload)
    {
        try { return await App.Bridge!.RequestAsync(method, payload(revision()), mutation: true); }
        catch (BridgeProtocolException ex) when (ex.Code == "revision_conflict")
        {
            remember((await App.Bridge!.RequestAsync(getMethod, new { })).Int("revision"));
            return await App.Bridge.RequestAsync(method, payload(revision()), mutation: true);
        }
    }

    private void ClearSavedTextLater()
    {
        _savedTextTimer ??= DispatcherQueue.CreateTimer();
        _savedTextTimer.Stop();
        _savedTextTimer.IsRepeating = false;
        _savedTextTimer.Interval = TimeSpan.FromSeconds(2);
        _savedTextTimer.Tick -= OnSavedTextTick;
        _savedTextTimer.Tick += OnSavedTextTick;
        _savedTextTimer.Start();
    }

    private void OnSavedTextTick(Microsoft.UI.Dispatching.DispatcherQueueTimer sender, object args)
    {
        sender.Stop();
        if (!_saving) _workingText.Text = string.Empty;
    }
}
