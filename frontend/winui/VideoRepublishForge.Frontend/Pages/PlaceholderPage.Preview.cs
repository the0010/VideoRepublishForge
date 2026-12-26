using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;
using static VideoRepublishForge.Frontend.Infrastructure.PageKit;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// A synthetic-only preview of the shared page widgets (badges, sub-navigation, setting rows, buttons, wrapping rows, empty state,
/// status bar, log drawer, expand / collapse, notices). It shows nothing of the user's data and sends nothing to the host; it exists so
/// the building blocks can be looked at (themes, 800 x 620) without opening a page that needs real data.
/// </summary>
public sealed partial class PlaceholderPage
{
    private UIElement BuildWidgetPreview()
    {
        var root = new StackPanel { Spacing = 12 };
        root.Children.Add(Section("共享部件预览（合成演示）"));

        // Status badges: text + glyph + colour.
        var badges = Row();
        foreach (var kind in Enum.GetValues<BadgeKind>()) badges.Children.Add(Badge(kind));
        root.Children.Add(Card(Section("状态徽标"), badges));

        // Sub-navigation: SelectorBar + panels.
        var panelA = new TextBlock { Text = "第一个标签的内容。", Style = (Style)Application.Current.Resources["VrfBodyTextStyle"] };
        var panelB = new TextBlock { Text = "第二个标签的内容。", Style = (Style)Application.Current.Resources["VrfBodyTextStyle"] };
        var panelC = new TextBlock { Text = "第三个标签的内容。", Style = (Style)Application.Current.Resources["VrfBodyTextStyle"] };
        var (bar, host, _) = TabSwitcher.Build(("转录队列", panelA), ("文本对齐", panelB), ("访问与选项", panelC));
        root.Children.Add(Card(Section("页内标签（SelectorBar）"), bar, host));

        // Setting rows.
        var rows = new StackPanel { Spacing = 0 };
        rows.Children.Add(SettingRow("减少动态效果", new ToggleSwitch { OnContent = "开", OffContent = "关" }, "页面切换和展开收起立即完成，进度仍会更新。"));
        rows.Children.Add(Divider());
        rows.Children.Add(SettingRow("计算后端", new ComboBox { ItemsSource = new[] { "自动", "CPU", "GPU" }, SelectedIndex = 0, HorizontalAlignment = HorizontalAlignment.Stretch }));
        root.Children.Add(Card(Section("设置行"), rows));

        // Buttons: accent / secondary / subtle / danger, in a wrapping row.
        var buttons = Row(Btn("开始", (_, _) => { }, accent: true), Btn("次要操作", (_, _) => { }), Subtle("低强调", (_, _) => { }),
            Danger("移除稿件", (_, _) => { }), Btn("再来一个按钮", (_, _) => { }), Btn("另一个操作", (_, _) => { }), Btn("较长名称的操作按钮", (_, _) => { }));
        root.Children.Add(Card(Section("按钮与换行行"), buttons));

        // Expand / collapse.
        var detail = new Border { Style = (Style)Application.Current.Resources["VrfCardStyle"], Child = Muted("这一块用高度过渡展开和收起；开启“减少动态效果”时立即完成。") };
        var toggle = Btn("展开 / 收起", (_, _) => AnimatedVisibility.SetShown(detail, detail.Visibility != Visibility.Visible));
        root.Children.Add(Card(Section("展开与收起"), toggle, detail));

        // Empty state.
        root.Children.Add(Card(Section("空状态"), new EmptyState { LineKind = nameof(LineIconKind.Film), Message = "队列为空。添加音频或视频，或把文件拖进窗口。", ActionText = "添加媒体…", MinHeight = 160 }));

        // Status bar + log.
        var start = Btn("开始转录", (_, _) => { }, accent: true);
        var statusBar = new WorkspaceStatusBar
        {
            Summary = "转录中 1 · 已完成 2 · 失败 0", Detail = "当前：lecture-01.mp4", ProgressVisible = true, ProgressValue = 42,
            Extra = new TextBox { Header = null, PlaceholderText = "保存到（留空 = 媒体所在目录）", MinWidth = 220 }, PrimaryAction = start,
        };
        var log = new LogViewer { Title = "日志" };
        var lines = 0;
        var addLines = Btn("追加几行日志", (_, _) => { for (var i = 0; i < 5; i++) log.Append($"[{DateTime.Now:HH:mm:ss}] 第 {++lines} 行：处理片段 {lines * 3}/120"); });
        root.Children.Add(Card(Section("状态栏与日志"), statusBar, addLines, log));

        // Notices (global stack in the main window).
        string[] sample = { "success", "warning", "error" };
        var notices = Row();
        foreach (var kind in sample)
        {
            var name = kind;
            notices.Children.Add(Btn(kind switch { "success" => "完成通知", "warning" => "警告通知", _ => "错误通知" }, (_, _) =>
            {
                var notifier = App.MainWindow?.Notifier;
                if (notifier is null) return;
                var (severity, text) = name switch
                {
                    "success" => (NoticeSeverity.Success, "已导入 3 个字幕（4 秒后自动消失）。"),
                    "warning" => (NoticeSeverity.Warning, "有 1 个文件缺少组件（8 秒后自动消失）。"),
                    _ => (NoticeSeverity.Error, "下载失败，需要手动关闭。"),
                };
                notifier.Post("preview-" + name, severity, text);
            }));
        }
        notices.Children.Add(Btn("最近通知", (sender, _) => App.MainWindow?.Notifier.ShowRecent((FrameworkElement)sender)));
        root.Children.Add(Card(Section("全局通知"), notices));
        return root;
    }
}
