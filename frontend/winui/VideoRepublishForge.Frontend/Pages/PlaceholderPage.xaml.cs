using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Navigation;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>Empty-state page for workflows that are not part of the P1 prototype.</summary>
public sealed partial class PlaceholderPage : Page
{
    public PlaceholderPage()
    {
        InitializeComponent();
    }

    protected override void OnNavigatedTo(NavigationEventArgs e)
    {
        base.OnNavigatedTo(e);

        var (title, description, scope) = (e.Parameter as string) switch
        {
            "speech" => ("语音转字幕",
                "逐媒体参数、转录/文本对齐、队列与预检。",
                "对应迁移计划 P4A（尚未迁移）。本页不会启动模型或子进程。"),
            "online" => ("在线视频",
                "URL 解析、格式选择、下载队列与交接。",
                "对应迁移计划 P4B（尚未迁移）。本页不会下载或访问网络。"),
            "submission" => ("视频投稿",
                "来源列表、逐视频表单、校验与上传队列。",
                "对应迁移计划 P4C（尚未迁移）。本页不会发布任何稿件。"),
            _ => ("未知页面", string.Empty, "未识别的占位页面参数。"),
        };

        PageTitle.Title = title;
        PageTitle.Description = description;
        ScopeText.Text = scope;
        if (PreviewHost.Children.Count == 0) PreviewHost.Children.Add(BuildWidgetPreview());
    }
}
