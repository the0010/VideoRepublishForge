using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Access and options of the online page. Cookie contents and the PO Token never reach this page (only a configured / valid status is
/// shown, and the token is typed in, never read back). One save bar holds all of it: it counts what differs from what the host last
/// reported and saves in one go (the Cookie source first, then the options). The default output folder is part of the same online-video
/// settings transaction on the host, so it is sent with the other options when it changed.
/// </summary>
public sealed partial class OnlinePage
{
    private static readonly (string Value, string Label)[] AuthSources =
    {
        ("none", "不使用 Cookie"), ("file", "Cookie 文件"), ("edge", "Edge 浏览器"), ("chrome", "Chrome 浏览器"),
        ("chromium", "Chromium 浏览器"), ("brave", "Brave 浏览器"), ("opera", "Opera 浏览器"), ("opera_gx", "Opera GX 浏览器"),
        ("vivaldi", "Vivaldi 浏览器"), ("arc", "Arc 浏览器"), ("firefox", "Firefox 浏览器"), ("librewolf", "LibreWolf 浏览器"),
    };

    // The status lines and the refresh button sit on the settings card (built in code, see BuildSettingsCard), not in the options dialog.
    private readonly StatusBadge AuthBadge = new();
    private readonly TextBlock AuthStatus = new() { Style = (Style)Application.Current.Resources["VrfBodyTextStyle"], VerticalAlignment = VerticalAlignment.Center };
    private readonly TextBlock PotStatus = new() { Style = (Style)Application.Current.Resources["VrfBodyTextStyle"], VerticalAlignment = VerticalAlignment.Center };
    private Button? _refreshCookieButton;
    private Button RefreshCookieButton => _refreshCookieButton ??= CreateRefreshCookieButton();

    private Button CreateRefreshCookieButton()
    {
        var button = new Button { Content = "刷新 Cookie" };
        button.Click += OnRefreshCookieClick;
        return button;
    }

    private JsonElement _optionsBaseline;
    private string _authSource = "none";
    private bool _loadingOptions;
    private bool _ready;      // set at the end of the constructor: NumberBox.Value="3" in the XAML raises ValueChanged while the page is still being built

    // ---- showing what the host has ---------------------------------------------------------
    private void ApplyAuth(JsonElement auth)
    {
        if (auth.ValueKind != JsonValueKind.Object) return;
        var source = auth.Str("source", "none");
        var label = AuthSources.FirstOrDefault(item => item.Value == source).Label ?? source;
        var configured = auth.Bool("configured");
        var valid = auth.Bool("valid");
        AuthBadge.Kind = !configured ? BadgeKind.Neutral : valid ? BadgeKind.Completed : BadgeKind.Failed;
        AuthBadge.Text = !configured ? "未配置" : valid ? "有效" : "无效或未更新";
        if (!configured) AuthStatus.Text = "部分站点需要登录 Cookie 才能解析或下载。";
        else
        {
            var updated = auth.Str("updated_at");
            AuthStatus.Text = $"{label}" + (valid ? $" · {auth.Int("cookie_count")} 条" : string.Empty) + (updated.Length > 0 ? $" · 更新于 {updated}" : string.Empty);
            if (auth.Str("hint").Length > 0) AuthStatus.Text += "\n" + auth.Str("hint");
        }
        var note = auth.Str("note");
        if (note.Length > 0) AuthStatus.Text += "\n" + note;
        var pending = AuthChanged();
        _authSource = source;
        if (!pending || AuthSourceBox.SelectedItem is null)
        {
            _loadingOptions = true;
            AuthSourceBox.SelectedItem = ((IEnumerable<ChoiceItem>)AuthSourceBox.ItemsSource).FirstOrDefault(item => item.Value == source);
            _loadingOptions = false;
        }
        if (AuthFileBox.Text.Length == 0 && auth.Str("file_name").Length > 0) AuthFileBox.PlaceholderText = auth.Str("file_name") + "（已配置）";
        ShowAuthFileRow();
        UpdateUnsaved();
    }

    private void ShowOptions(JsonElement options)
    {
        _optionsBaseline = options.Clone();
        _loadingOptions = true;
        try
        {
            ConcurrentBox.Value = options.Int("max_concurrent_downloads", 3);
            AutoTranslateSwitch.IsOn = options.Bool("auto_translate_subtitles", true);
            ThumbnailSwitch.IsOn = options.Bool("download_thumbnail", true);
            EmbedMetadataSwitch.IsOn = options.Bool("embed_metadata", true);
            NormalizeSubtitlesSwitch.IsOn = options.Bool("normalize_online_subtitles");
            AutoSwitchSwitch.IsOn = options.Bool("auto_switch_to_result_page", true);
            AuthAutoRefreshSwitch.IsOn = options.Bool("auth_auto_refresh", true);
            AuthRefreshBeforeParseSwitch.IsOn = options.Bool("auth_refresh_before_parse");
            CookieCleaningSwitch.IsOn = options.Bool("cookie_cleaning_enabled", true);
            PotEnabledSwitch.IsOn = options.Bool("pot_provider_enabled");
            PotTimeoutBox.Value = options.Int("pot_provider_timeout_seconds", 10);
            AudioLanguagesBox.Text = string.Join(", ", options.Strings("preferred_audio_languages"));
            ProxyBox.Text = options.Str("proxy");
            YtDlpPathBox.Text = options.Str("yt_dlp_path");
            FfmpegPathBox.Text = options.Str("ffmpeg_path");
            FfprobePathBox.Text = options.Str("ffprobe_path");
            TimeoutBox.Value = options.Int("timeout_seconds", 30);
            RetriesBox.Value = options.Int("retries", 3);
            PoTokenBox.Password = string.Empty;
            AuthFileBox.Text = string.Empty;
        }
        finally { _loadingOptions = false; }
        UpdateUnsaved();
    }

    private static string PotStatusText(JsonElement auth, JsonElement options)
    {
        var pot = auth.Str("pot");
        return (options.Bool("pot_provider_enabled", auth.Bool("pot_enabled")) ? (pot.Length > 0 ? pot : "已启用") : "未启用")
            + (options.Bool("po_token_configured", auth.Bool("pot_token_configured")) ? " · 已配置 PO Token" : " · 未配置 PO Token");
    }

    private void ShowAuthFileRow() =>
        AuthFileRow.Visibility = (AuthSourceBox.SelectedItem as ChoiceItem)?.Value == "file" ? Visibility.Visible : Visibility.Collapsed;

    // ---- what differs ---------------------------------------------------------------------
    private bool AuthChanged()
    {
        if (AuthSourceBox.SelectedItem is not ChoiceItem source) return false;
        return source.Value != _authSource || (source.Value == "file" && AuthFileBox.Text.Trim().Length > 0);
    }

    /// <summary>Only the options the user changed (the token only when something was typed). The default output folder and the online subtitle timing have no control in the Qt dialog either; the host keeps their saved values.</summary>
    private Dictionary<string, object?> CollectOptionChanges()
    {
        var changes = new Dictionary<string, object?>();
        if (_optionsBaseline.ValueKind != JsonValueKind.Object) return changes;
        var saved = _optionsBaseline;
        void Flag(string key, bool now, bool fallback = false) { if (now != saved.Bool(key, fallback)) changes[key] = now; }
        void Count(string key, double now, long fallback)
        {
            if (!double.IsNaN(now) && (long)Math.Round(now) != saved.Int(key, fallback)) changes[key] = (int)Math.Round(now);
        }
        void Text(string key, string now) { if (now.Trim() != saved.Str(key)) changes[key] = now.Trim(); }
        Count("max_concurrent_downloads", ConcurrentBox.Value, 3);
        Flag("auto_translate_subtitles", AutoTranslateSwitch.IsOn, true);
        Flag("download_thumbnail", ThumbnailSwitch.IsOn, true);
        Flag("embed_metadata", EmbedMetadataSwitch.IsOn, true);
        Flag("normalize_online_subtitles", NormalizeSubtitlesSwitch.IsOn);
        Flag("auto_switch_to_result_page", AutoSwitchSwitch.IsOn, true);
        Flag("auth_auto_refresh", AuthAutoRefreshSwitch.IsOn, true);
        Flag("auth_refresh_before_parse", AuthRefreshBeforeParseSwitch.IsOn);
        Flag("cookie_cleaning_enabled", CookieCleaningSwitch.IsOn, true);
        Flag("pot_provider_enabled", PotEnabledSwitch.IsOn);
        Count("pot_provider_timeout_seconds", PotTimeoutBox.Value, 10);
        var languages = AudioLanguagesBox.Text.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToList();
        if (!languages.SequenceEqual(saved.Strings("preferred_audio_languages"))) changes["preferred_audio_languages"] = languages;
        if (PoTokenBox.Password.Length > 0) changes["po_token"] = PoTokenBox.Password;
        Text("proxy", ProxyBox.Text);
        Text("yt_dlp_path", YtDlpPathBox.Text);
        Text("ffmpeg_path", FfmpegPathBox.Text);
        Text("ffprobe_path", FfprobePathBox.Text);
        Count("timeout_seconds", TimeoutBox.Value, 30);
        Count("retries", RetriesBox.Value, 3);
        return changes;
    }

    private void UpdateUnsaved()
    {
        if (_loadingOptions || !_ready) return;
        OptionsBar.Count = CollectOptionChanges().Count + (AuthChanged() ? 1 : 0);
    }

    private void OnOptionEdited()
    {
        if (_loadingOptions || !_ready) return;
        SetOptionsError(string.Empty);
        UpdateUnsaved();
    }

    private void OnOptionTextChanged(object sender, TextChangedEventArgs e) => OnOptionEdited();
    private void OnOptionToggled(object sender, RoutedEventArgs e) => OnOptionEdited();
    private void OnOptionNumberChanged(NumberBox sender, NumberBoxValueChangedEventArgs args) => OnOptionEdited();
    private void OnOptionSelectionChanged(object sender, SelectionChangedEventArgs e) => OnOptionEdited();
    private void OnPoTokenChanged(object sender, RoutedEventArgs e) => OnOptionEdited();

    private void OnAuthSourceChanged(object sender, SelectionChangedEventArgs e)
    {
        ShowAuthFileRow();
        OnOptionEdited();
    }

    // ---- saving ----------------------------------------------------------------------------
    private async void OnSaveOptionsClick(object sender, RoutedEventArgs e) => await SaveOptionsAsync();

    private void SetOptionsError(string message)
    {
        OptionsBar.ErrorMessage = message;
        OptionsError.Text = message;
        OptionsError.Visibility = message.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    private Task SaveOptionsAsync() => RunAsync(async () =>
    {
        SetOptionsError(string.Empty);
        var authChanged = AuthChanged();
        var changes = CollectOptionChanges();
        try
        {
            if (authChanged && AuthSourceBox.SelectedItem is ChoiceItem source)
            {
                var reply = await App.Bridge!.RequestAsync("online.set_auth", HostUi.Args(("source", source.Value),
                    ("file_path", source.Value == "file" && AuthFileBox.Text.Trim().Length > 0 ? AuthFileBox.Text.Trim() : null)), mutation: true);
                AuthFileBox.Text = string.Empty;
                ApplySnapshot(reply.Obj("snapshot"));
            }
            if (changes.Count > 0)
            {
                var reply = await App.Bridge!.RequestAsync("online.set_options", new { changes }, mutation: true);
                var snapshot = reply.Obj("snapshot");
                _defaultOutput = snapshot.Str("output_dir", _defaultOutput);
                ApplySnapshot(snapshot);
                ShowOptions(snapshot.Obj("options"));
                var notice = snapshot.Str("notice");
                Say(notice.Length > 0 ? "选项已保存。" + notice : "选项已保存；同时下载数、访问令牌等在当前任务结束后生效。", InfoBarSeverity.Success);
            }
            else if (authChanged) Say("Cookie 来源已保存。", InfoBarSeverity.Success);
            else Say("选项没有变化。", InfoBarSeverity.Informational);
        }
        catch (BridgeProtocolException ex) when (ex.Field is { } field)
        {
            ShowOptionError(field, ex.Message);
        }
        UpdateUnsaved();
    });

    private void OnRevertOptionsClick(object sender, RoutedEventArgs e)
    {
        if (_optionsBaseline.ValueKind == JsonValueKind.Object) ShowOptions(_optionsBaseline);
        _loadingOptions = true;
        AuthSourceBox.SelectedItem = ((IEnumerable<ChoiceItem>)AuthSourceBox.ItemsSource).FirstOrDefault(item => item.Value == _authSource);
        _loadingOptions = false;
        ShowAuthFileRow();
        SetOptionsError(string.Empty);
        UpdateUnsaved();
    }

    /// <summary>A value the host refused: its message in the save bar, its group opened, the field in view and focused.</summary>
    private void ShowOptionError(string field, string message)
    {
        SetOptionsError(message);
        (Control? Target, Expander? Group) found = field switch
        {
            "max_concurrent_downloads" => (ConcurrentBox, null),
            "proxy" => (ProxyBox, null),
            "timeout_seconds" => (TimeoutBox, null),
            "retries" => (RetriesBox, null),
            "preferred_audio_languages" => (AudioLanguagesBox, null),
            "auth_file_path" => (AuthFileBox, null),
            "yt_dlp_path" => (YtDlpPathBox, null),
            "ffmpeg_path" => (FfmpegPathBox, null),
            "ffprobe_path" => (FfprobePathBox, null),
            "po_token" => (PoTokenBox, null),
            "pot_provider_timeout_seconds" => (PotTimeoutBox, null),
            _ => (null, null),
        };
        if (found.Group is not null) found.Group.IsExpanded = true;
        found.Target?.StartBringIntoView();
        found.Target?.Focus(FocusState.Programmatic);
    }

    // ---- immediate actions -----------------------------------------------------------------
    private async void OnPickCookieFileClick(object sender, RoutedEventArgs e)
    {
        try
        {
            var file = await HostUi.PickFileAsync(".txt", ".cookies");
            if (file is not null)
            {
                AuthFileBox.Text = file;
                AuthSourceBox.SelectedItem = ((IEnumerable<ChoiceItem>)AuthSourceBox.ItemsSource).First(item => item.Value == "file");
            }
        }
        catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); }
    }

    private async void OnRefreshCookieClick(object sender, RoutedEventArgs e) => await RunAsync(async () =>
    {
        await App.Bridge!.RequestAsync("online.refresh_cookies", new { }, mutation: true);
        Say("正在刷新 Cookie，完成后状态会更新。", InfoBarSeverity.Informational);
    });

    private async void OnPickYtDlpClick(object sender, RoutedEventArgs e) => await PickToolAsync(YtDlpPathBox);
    private async void OnPickFfmpegClick(object sender, RoutedEventArgs e) => await PickToolAsync(FfmpegPathBox);
    private async void OnPickFfprobeClick(object sender, RoutedEventArgs e) => await PickToolAsync(FfprobePathBox);

    private async Task PickToolAsync(TextBox target)
    {
        try
        {
            var file = await HostUi.PickFileAsync(".exe");
            if (file is not null) target.Text = file;
        }
        catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); }
    }

    private async void OnClearPoTokenClick(object sender, RoutedEventArgs e)
    {
        if (!await PageKit.ConfirmAsync(XamlRoot, "清除已保存的 PO Token？", "只清除手动保存的 PO Token；自动生成（POT 服务）的设置不变。", "清除")) return;
        await RunAsync(async () =>
        {
            var reply = await App.Bridge!.RequestAsync("online.set_options", new { changes = new Dictionary<string, object?> { ["po_token"] = string.Empty } }, mutation: true);
            ApplySnapshot(reply.Obj("snapshot"));
            PoTokenBox.Password = string.Empty;
            Say("已清除保存的 PO Token。", InfoBarSeverity.Success);
        });
    }

    private void UpdateOptionsAvailability(bool connected, bool free)
    {
        // Saving is allowed while the options are not busy; the access and options page itself is usable without the download components.
        OptionsBar.CanSave = connected && !_busy;
        RefreshCookieButton.IsEnabled = free;
        ClearPoTokenButton.IsEnabled = free;
    }
}
