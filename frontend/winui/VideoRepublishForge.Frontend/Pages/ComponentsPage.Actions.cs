using System.Text;
using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using static VideoRepublishForge.Frontend.Infrastructure.PageKit;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>The commands a component row sends, the detail and link dialogs, and the OpenCode CLI row.</summary>
public sealed partial class ComponentsPage
{
    private async void OnRowAction(ComponentRow row, ComponentAction action)
    {
        var id = row.ComponentId;
        switch (action)
        {
            case ComponentAction.Check:
                await RunAsync(async () => Apply(await App.Bridge!.RequestAsync("components.check", new { component_id = id }, mutation: true)), "无法开始检查");
                break;
            case ComponentAction.Install:
                await RunAsync(async () => Apply(await App.Bridge!.RequestAsync("components.install", new { component_id = id }, mutation: true)), "无法开始安装");
                break;
            case ComponentAction.Cancel:
            case ComponentAction.CancelConsent:
                // Cancelling is an interrupt: it is sent at once, whatever else the page is doing.
                await RunImmediate(async () => Apply(await App.Bridge!.RequestAsync("components.cancel", new { component_id = id }, mutation: true)),
                    reason => Say(reason, InfoBarSeverity.Error), "无法取消");
                break;
            case ComponentAction.RetryOfficial:
                await RunAsync(async () => Apply(await App.Bridge!.RequestAsync("components.retry_official", new { component_id = id }, mutation: true)), "无法重试");
                break;
            case ComponentAction.Fallback:
                await FallbackAsync(id);
                break;
            case ComponentAction.Import:
                await ImportAsync(id);
                break;
            case ComponentAction.Reveal:
            {
                var path = _views.TryGetValue(id, out var view) ? view.Str("path") : string.Empty;
                var error = HostUi.Reveal(path);
                if (error is not null) Say(error, InfoBarSeverity.Warning);
                break;
            }
            case ComponentAction.Details:
                await ShowDetailsAsync(id);
                break;
        }
    }

    private async void OnVersionsRequested(ComponentRow row) =>
        await RunAsync(async () => Apply(await App.Bridge!.RequestAsync("components.versions", new { component_id = row.ComponentId }, mutation: true)), "读取官方版本失败");

    private async void OnVersionChosen(ComponentRow row, string version) =>
        await RunAsync(async () => Apply(await App.Bridge!.RequestAsync("components.check",
            HostUi.Args(("component_id", row.ComponentId), ("version", version.Length > 0 ? version : null)), mutation: true)), "无法开始检查所选版本");

    private async Task ImportAsync(string id)
    {
        IReadOnlyList<string> files;
        try { files = await HostUi.PickFilesAsync(); }
        catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
        if (files.Count == 0) return;
        await RunAsync(async () =>
            Apply(await App.Bridge!.RequestAsync("components.import_local", new { component_id = id, paths = files }, mutation: true)), "无法导入离线制品");
    }

    private async Task FallbackAsync(string id) => await RunAsync(async () =>
    {
        // A fresh decision every time: the host binds the answer to this operation and does not remember it.
        var result = await HostUi.RequestWithDecisionsAsync(XamlRoot, "components.approve_fallback",
            d => HostUi.Args(("component_id", id), ("decision_id", d)), mutation: true);
        if (result is null || result.Value.Str("status") == "cancelled") { Say("未使用兜底来源。", InfoBarSeverity.Informational); return; }
        Apply(result.Value);
    }, "无法使用兜底来源");

    // ---- details and links ------------------------------------------------------------------------------------------------------------

    private static TextBlock Line(string text, bool muted = false) =>
        new() { Text = text, TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true, Style = muted ? (Style)Application.Current.Resources["VrfMutedTextStyle"] : null };

    private async Task ShowDetailsAsync(string id)
    {
        await RunAsync(async () =>
        {
            var d = (await App.Bridge!.RequestAsync("components.details", new { component_id = id })).Clone();
            string Or(string value) => value.Length > 0 ? value : "-";
            var facts = new (string Name, string Value)[]
            {
                ("名称", Or(d.Str("name"))), ("用途", Or(d.Str("description"))), ("类型", Or(d.Str("kind"))),
                ("当前来源", Or(d.Str("source"))), ("当前健康状态", Or(d.Str("health"))), ("当前路径", Or(d.Str("path"))),
                ("当前版本", Or(d.Str("version"))), ("托管路径", Or(d.Str("managed_path"))), ("托管版本", Or(d.Str("managed_version"))),
                ("托管包身份", Or(d.Str("managed_identity"))), ("候选版本", Or(d.Str("candidate_version"))),
                ("候选来源", Or(d.Str("candidate_source"))), ("总下载大小", d.Int("total_size") > 0 ? FormatBytes(d.Int("total_size")) : "-"),
                ("操作阶段", Or(d.Str("phase_text"))), ("操作 ID", Or(d.Str("operation_id"))),
                ("正在提交", d.Bool("committing") ? "是" : "否"), ("可取消", d.Bool("cancellable") ? "是" : "否"),
            };
            var text = new StringBuilder();
            var panel = new StackPanel { Spacing = 8 };
            var grid = new Grid { ColumnSpacing = 14, RowSpacing = 6 };
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            for (var i = 0; i < facts.Length; i++)
            {
                grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
                var name = Line(facts[i].Name, muted: true); var value = Line(facts[i].Value);
                Grid.SetRow(name, i); Grid.SetRow(value, i); Grid.SetColumn(value, 1);
                grid.Children.Add(name); grid.Children.Add(value);
                text.AppendLine($"{facts[i].Name}：{facts[i].Value}");
            }
            panel.Children.Add(grid);
            if (d.Str("managed_identity_json").Length > 0)
            {
                panel.Children.Add(new Expander { Header = "托管包身份（完整）", HorizontalAlignment = HorizontalAlignment.Stretch, Content = Line(d.Str("managed_identity_json")) });
                text.AppendLine().AppendLine(d.Str("managed_identity_json"));
            }
            panel.Children.Add(Section("候选制品"));
            text.AppendLine().AppendLine("候选制品");
            var artifacts = d.Items("artifacts");
            if (artifacts.Count == 0) { panel.Children.Add(Line("尚无候选制品")); text.AppendLine("尚无候选制品"); }
            for (var i = 0; i < artifacts.Count; i++)
            {
                var a = artifacts[i];
                var entry = $"{i + 1}. {a.Str("filename")} · {FormatBytes(a.Int("size"))} · {a.Str("source_type")}\nSHA-256：{a.Str("sha256")}\nURL：{a.Str("url")}";
                panel.Children.Add(Line(entry));
                text.AppendLine(entry);
            }
            panel.Children.Add(Section("许可"));
            var license = d.Obj("license");
            var licenseText = license.ValueKind == JsonValueKind.Object ? $"{license.Str("name")}\n{license.Str("url")}" : "未提供许可信息";
            panel.Children.Add(Line(licenseText));
            text.AppendLine().AppendLine("许可").AppendLine(licenseText);
            if (d.Bool("fallback_note"))
            {
                var note = "此候选来自（或正在询问是否使用）随程序发布的本地兜底清单。使用兜底来源需要对每次操作逐次明确同意，本次选择不会被永久记忆。";
                panel.Children.Add(Line(note, muted: true));
                text.AppendLine().AppendLine(note);
            }
            panel.Children.Add(Section("完整错误"));
            var error = d.Str("error").Length > 0 ? d.Str("error") : "无";
            panel.Children.Add(Line(error));
            text.AppendLine().AppendLine("完整错误").AppendLine(error);
            var dialog = HostUi.CreateDialog(XamlRoot, $"{d.Str("name")} 组件详情",
                new ScrollViewer { Content = panel, MaxHeight = 460, VerticalScrollBarVisibility = ScrollBarVisibility.Auto },
                primary: "复制详情", close: "关闭");
            if (await dialog.ShowAsync() == ContentDialogResult.Primary)
            {
                var package = new Windows.ApplicationModel.DataTransfer.DataPackage();
                package.SetText(text.ToString());
                Windows.ApplicationModel.DataTransfer.Clipboard.SetContent(package);
                Say("已复制组件详情。", InfoBarSeverity.Success);
            }
        }, "读取组件详情失败");
    }

    // ---- OpenCode CLI (the translation provider "OpenCode (local)") -------------------------------------------------------------------------

    /// <summary>
    /// The OpenCode CLI card of the tools group, as in Qt (gui/components/opencode_cli_card.py): the icon, "OpenCode CLI" and "{status} · Free 模型翻译" at the left; at the
    /// right "立即安装" (it becomes "取消安装" while installing), "导入" with its icon, the folder icon button and the main button "检查".
    /// </summary>
    private sealed class OpenCodeRow
    {
        private readonly ComponentsPage _page;
        private readonly TextBlock _status = Muted();
        private readonly Button _install = new() { Content = "立即安装" };
        private readonly Button _import = new();
        private readonly Button _folder = new() { Padding = new Thickness(9, 5, 9, 5) };
        private readonly Button _check = new() { Content = "检查", MinWidth = 88 };
        private string _folderPath = string.Empty;
        private bool _installing;
        private bool _busy;
        private string _lastMessage = string.Empty;

        public OpenCodeRow(ComponentsPage page)
        {
            _page = page;
            _install.Click += async (_, _) => await ActAsync(_installing ? "cancel" : "install");
            _check.Click += async (_, _) => await ActAsync("check");
            _import.Click += async (_, _) => await ImportAsync();
            _folder.Click += (_, _) => { var error = HostUi.Reveal(_folderPath); if (error is not null) Say(error, InfoBarSeverity.Warning); };
            _check.Style = (Style)Application.Current.Resources["VrfAccentButtonStyle"];
            _import.Content = new StackPanel
            {
                Orientation = Orientation.Horizontal, Spacing = 6,
                Children = { LineIcon.Create(LineIconKind.Download, 16), new TextBlock { Text = "导入", VerticalAlignment = VerticalAlignment.Center } },
            };
            _folder.Content = LineIcon.Create(LineIconKind.Folder, 16);
            ToolTipService.SetToolTip(_install, "从官方来源一键安装 OpenCode v2 CLI");
            ToolTipService.SetToolTip(_import, "选择并导入官方 opencode.exe");
            ToolTipService.SetToolTip(_folder, "打开组件目录");
            AutomationProperties.SetName(_install, "立即安装 OpenCode CLI");
            AutomationProperties.SetName(_import, "导入 OpenCode CLI");
            AutomationProperties.SetName(_folder, "打开组件目录：OpenCode CLI");
            AutomationProperties.SetName(_check, "检查 OpenCode CLI");

            var name = new TextBlock { Text = "OpenCode CLI", Style = (Style)Application.Current.Resources["VrfSubsectionTitleStyle"], VerticalAlignment = VerticalAlignment.Center };
            ToolTipService.SetToolTip(name, "OpenCode (local) 需要官方 v2 CLI；可从官方来源安装，或导入 opencode.exe。");
            var text = new StackPanel { Spacing = 2, VerticalAlignment = VerticalAlignment.Center };
            text.Children.Add(name);
            text.Children.Add(_status);
            var actions = new WrapPanel { HorizontalSpacing = 8, VerticalSpacing = 6, VerticalAlignment = VerticalAlignment.Center, HorizontalAlignment = HorizontalAlignment.Right };
            foreach (var button in new[] { _install, _import, _folder, _check }) actions.Children.Add(button);
            var icon = new ContentControl { Content = LineIcon.Create(LineIconKind.Code, (double)Application.Current.Resources["VrfIconSizeCard"]), VerticalAlignment = VerticalAlignment.Center, IsTabStop = false };
            var grid = new Grid { ColumnSpacing = 12, Padding = new Thickness(0, 10, 0, 10) };
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            Grid.SetColumn(text, 1);
            Grid.SetColumn(actions, 2);
            grid.Children.Add(icon);
            grid.Children.Add(text);
            grid.Children.Add(actions);
            Root = grid;
            SetStatus("未安装");
        }

        public FrameworkElement Root { get; }

        private void SetStatus(string status) => _status.Text = $"{status} · Free 模型翻译";

        public void Apply(JsonElement view, bool announce)
        {
            if (view.ValueKind != JsonValueKind.Object) return;
            _folderPath = view.Str("folder");
            _busy = view.Bool("busy");
            _installing = view.Bool("installing");
            var level = view.Str("level");
            SetStatus(view.Str("status"));
            _install.Content = _installing ? "取消安装" : "立即安装";
            // While something runs, check and import wait; the install button turns into the way to cancel the install (Qt).
            _install.IsEnabled = Connected && (!_busy || _installing);
            _check.IsEnabled = _import.IsEnabled = Connected && !_busy;
            _folder.IsEnabled = Connected;
            var message = view.Str("message");
            if (!_busy && message.Length > 0 && message != _lastMessage && announce)
                Notify("components.opencode", "OpenCode CLI：" + message, level switch { "error" => InfoBarSeverity.Error, "warning" => InfoBarSeverity.Warning, _ => InfoBarSeverity.Success });
            _lastMessage = message;
        }

        private async Task ActAsync(string action) => await _page.RunAsync(async () =>
            Apply((await App.Bridge!.RequestAsync("components.opencode", new { action }, mutation: true)).Obj("opencode"), announce: false), "OpenCode CLI 操作失败");

        private async Task ImportAsync()
        {
            string? file;
            try { file = await HostUi.PickFileAsync(".exe"); }
            catch (Exception ex) { Say($"无法打开文件选择器：{ex.Message}", InfoBarSeverity.Error); return; }
            if (file is null) return;
            await _page.RunAsync(async () =>
                Apply((await App.Bridge!.RequestAsync("components.opencode", new { action = "import", path = file }, mutation: true)).Obj("opencode"), announce: false), "导入 OpenCode CLI 失败");
        }
    }
}
