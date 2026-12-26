using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>Settings are patched at the host; fields unknown to this page remain in the full snapshot.</summary>
public sealed partial class HostSettingsPage : Page
{
    private readonly ComboBox _theme = new() { Header = "应用主题", Width = 220 };
    private readonly Button _save = new() { Content = "提交主题设置", IsEnabled = false };
    private readonly Button _reload = new() { Content = "读取最新修订", IsEnabled = false };
    private readonly TextBlock _status = new() { Text = "正在获取宿主设置…", TextWrapping = TextWrapping.Wrap };
    private long _revision;

    public HostSettingsPage()
    {
        InitializeComponent();
        NavigationCacheMode = Microsoft.UI.Xaml.Navigation.NavigationCacheMode.Required;
        var content = new StackPanel { Margin = new Thickness(24, 18, 24, 18), Spacing = 16 };
        content.Children.Add(new Controls.PageHeader
        {
            Title = "设置（合成会话）", Description = "主题变更交由后台服务合并完整设置。",
            HelpText = "主题变更交由 Python 宿主合并完整设置。当前实验不读取或保存真实用户配置。",
        });
        foreach (var label in new[] { "浅色", "深色", "跟随系统" }) _theme.Items.Add(label);
        content.Children.Add(_theme);
        content.Children.Add(_save);
        content.Children.Add(_reload);
        content.Children.Add(_status);
        Content = new ScrollViewer { Content = content };
        Loaded += async (_, _) =>
        {
            if (App.Bridge is null || App.BridgeBootstrap is null) return;
            App.Bridge.Disconnected -= OnDisconnected;
            App.Bridge.Disconnected += OnDisconnected;
            try
            {
                await App.BridgeBootstrap;
                await ReadSettingsAsync(keepSelection: _theme.SelectedIndex >= 0);
            }
            catch (Exception ex) { _status.Text = $"设置读取失败：{ex.Message}"; }
        };
        Unloaded += (_, _) => { if (App.Bridge is not null) App.Bridge.Disconnected -= OnDisconnected; };
        _reload.Click += async (_, _) =>
        {
            try { await ReadSettingsAsync(keepSelection: true); }
            catch (Exception ex) { _status.Text = $"设置读取失败：{ex.Message} 当前选择已保留。"; }
        };
        _save.Click += async (_, _) =>
        {
            _save.IsEnabled = false;
            _reload.IsEnabled = false;
            _theme.IsEnabled = false;
            try
            {
                var theme = _theme.SelectedIndex switch { 1 => "dark", 2 => "auto", _ => "light" };
                var result = await App.Bridge!.RequestAsync("settings.update", new { expected_revision = _revision, changes = new { theme } }, mutation: true);
                _revision = result.GetProperty("revision").GetInt64();
                var actual = result.GetProperty("settings").GetProperty("theme").GetString();
                _theme.SelectedIndex = actual switch { "dark" => 1, "auto" => 2, _ => 0 };
                App.MainWindow?.ApplyTheme(actual switch { "dark" => ElementTheme.Dark, "auto" => ElementTheme.Default, _ => ElementTheme.Light });
                _status.Text = "宿主已确认主题设置（仅当前合成会话）。";
            }
            catch (Exception ex) { _status.Text = $"设置未提交：{ex.Message} 当前选择已保留。"; }
            finally
            {
                _save.IsEnabled = App.Bridge?.IsConnected == true;
                _reload.IsEnabled = _save.IsEnabled;
                _theme.IsEnabled = _save.IsEnabled;
            }
        };
    }

    private void OnDisconnected(string reason) => DispatcherQueue.TryEnqueue(() =>
    {
        _save.IsEnabled = false;
        _reload.IsEnabled = false;
        _theme.IsEnabled = false;
        _status.Text = reason;
    });

    private async Task ReadSettingsAsync(bool keepSelection)
    {
        _save.IsEnabled = false;
        _reload.IsEnabled = false;
        _theme.IsEnabled = false;
        try
        {
            var result = await App.Bridge!.RequestAsync("settings.get", new { });
            _revision = result.GetProperty("revision").GetInt64();
            if (!keepSelection)
                _theme.SelectedIndex = result.GetProperty("settings").GetProperty("theme").GetString() switch { "dark" => 1, "auto" => 2, _ => 0 };
            _status.Text = keepSelection ? "已取得宿主最新修订，当前选择已保留；核对后可重新提交。" : "设置已从宿主读取。";
        }
        finally
        {
            _save.IsEnabled = App.Bridge?.IsConnected == true;
            _reload.IsEnabled = _save.IsEnabled;
            _theme.IsEnabled = _save.IsEnabled;
        }
    }
}
