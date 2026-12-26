using System.Text;
using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using Windows.Storage.Pickers;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// UI plumbing shared by all host-backed pages: one-use decisions, file pickers and error text.
/// Pages never invent a decision outcome: the host issues the question (<c>status = needs_decision</c>),
/// the user answers here, and the host verifies the answer when the command is repeated.
/// </summary>
internal static class HostUi
{
    private static readonly Dictionary<string, string> OptionLabels = new()
    {
        ["proceed"] = "继续", ["continue"] = "继续使用现有译文", ["retranslate"] = "整篇重译",
        ["rename"] = "另存为副本", ["overwrite"] = "覆盖已有文件", ["cancel"] = "取消",
        ["disable"] = "关闭风险项并保存",
    };

    private static readonly string[] OptionOrder = { "disable", "proceed", "continue", "rename", "overwrite", "retranslate" };

    private static int Rank(string option)
    {
        var index = Array.IndexOf(OptionOrder, option);
        return index < 0 ? 99 : index;
    }

    /// <summary>
    /// The only place a <see cref="ContentDialog"/> is created. A dialog lives in the popup layer, outside RootGrid, so
    /// it never inherits RootGrid.RequestedTheme: without this it would follow the system theme at start-up instead of the
    /// theme the user chose (light page with a dark dialog, or the other way round). The effective theme of the
    /// window content is copied onto the dialog, the XamlRoot is set, and the default button is the cancelling one unless
    /// the caller says otherwise (one-use decisions must not default to the destructive choice).
    /// Empty button texts are left unset so the dialog shows only the buttons that have a text.
    /// </summary>
    public static ContentDialog CreateDialog(
        XamlRoot root, string title, object? content = null, string? primary = null, string? secondary = null,
        string? close = null, ContentDialogButton defaultButton = ContentDialogButton.Close)
    {
        var dialog = new ContentDialog { XamlRoot = root, Title = title, DefaultButton = defaultButton };
        if (content is not null) dialog.Content = content;
        if (!string.IsNullOrEmpty(primary)) dialog.PrimaryButtonText = primary;
        if (!string.IsNullOrEmpty(secondary)) dialog.SecondaryButtonText = secondary;
        if (!string.IsNullOrEmpty(close)) dialog.CloseButtonText = close;
        ApplyTheme(dialog, root);
        return dialog;
    }

    /// <summary>Copies the effective theme of the window content onto <paramref name="dialog"/> (a no-op while it is unknown).</summary>
    public static void ApplyTheme(FrameworkElement dialog, XamlRoot root)
    {
        if (SystemAppearance.HighContrast) return;  // the high contrast resources only apply while the element theme stays Default
        var theme = root.Content is FrameworkElement content ? content.ActualTheme : PrototypeSettings.Theme;
        if (theme is ElementTheme.Light or ElementTheme.Dark) dialog.RequestedTheme = theme;
    }

    /// <summary>Builds a request payload and omits null entries (the host treats a present key as given).</summary>
    public static Dictionary<string, object?> Args(params (string Key, object? Value)[] items) =>
        items.Where(item => item.Value is not null).ToDictionary(item => item.Key, item => item.Value);

    public static string Describe(Exception error) => HostJson.Describe(error);

    /// <summary>
    /// Sends <paramref name="payload"/>; while the host asks for a decision, shows it and repeats the
    /// command with the answered <c>decision_id</c>. Returns null when the user cancelled.
    /// </summary>
    public static Task<JsonElement?> RequestWithDecisionsAsync(
        XamlRoot root, string method, Func<string?, object> payload, bool mutation = true, TimeSpan? timeout = null) =>
        RequestCoreAsync(root, method, (decision, _) => payload(decision), perRow: false, mutation, timeout);

    /// <summary>
    /// Like <see cref="RequestWithDecisionsAsync"/> for commands that accept <c>disabled_rows</c>: when the host asks
    /// about risky rules the user can keep or close each listed row (E03). The chosen rows reach the repeated command
    /// as the second argument of <paramref name="payload"/>; the answer is still valid once, for that save only.
    /// </summary>
    public static Task<JsonElement?> RequestWithRowChoicesAsync(
        XamlRoot root, string method, Func<string?, IReadOnlyList<int>?, object> payload, bool mutation = true,
        TimeSpan? timeout = null) =>
        RequestCoreAsync(root, method, payload, perRow: true, mutation, timeout);

    private static async Task<JsonElement?> RequestCoreAsync(
        XamlRoot root, string method, Func<string?, IReadOnlyList<int>?, object> payload, bool perRow, bool mutation,
        TimeSpan? timeout)
    {
        string? decisionId = null;
        IReadOnlyList<int>? rows = null;
        for (var attempt = 0; attempt < 4; attempt++)
        {
            var result = await App.Bridge!.RequestAsync(method, payload(decisionId, rows), mutation, timeout);
            if (!result.NeedsDecision()) return result.Str("status") == "cancelled" ? null : result;
            var decision = result.Obj("decision");
            var options = decision.Strings("options");
            string option;
            IReadOnlyList<int>? chosenRows = null;
            if (perRow && result.Str("kind") == "common_words" && result.Bool("risks_complete") && result.Items("risks").Count > 0)
                (option, chosenRows) = await AskRisksAsync(root, result, options);
            else
                option = await AskAsync(root, result, options);
            var scope = decision.Str("scope");
            var id = decision.Str("decision_id");
            await App.Bridge!.RequestAsync("decisions.respond",
                new { decision_id = id, scope, option }, mutation: true);
            if (option == "cancel") return null;
            decisionId = id;
            rows = chosenRows;
        }
        throw new InvalidOperationException("多次要求确认仍未完成，已中止本次操作。");
    }

    /// <summary>
    /// The common-word risk dialog (same content as the Qt one): every risky row with a "keep enabled" box, "close all"
    /// and "restore". Only rows the host listed can be closed; the choice is bound to this one save.
    /// </summary>
    private static async Task<(string Option, IReadOnlyList<int>? Rows)> AskRisksAsync(
        XamlRoot root, JsonElement result, IReadOnlyList<string> options)
    {
        var risks = result.Items("risks");
        var labels = result.Obj("labels");
        var canClose = options.Contains("disable");
        var boxes = new List<(int Row, CheckBox Box, bool Enabled)>();
        var summary = new TextBlock { TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true };
        var list = new StackPanel { Spacing = 8 };
        foreach (var risk in risks)
        {
            var row = (int)risk.Int("row_index");
            var enabled = risk.Bool("enabled");
            var box = new CheckBox { IsChecked = enabled, IsEnabled = canClose && enabled, MinWidth = 0, Content = "保留启用" };
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(box, $"第 {row + 1} 行：{risk.Str("source")}，保留启用");
            boxes.Add((row, box, enabled));
            var grid = new Grid { ColumnSpacing = 10, RowSpacing = 2 };
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            Grid.SetRowSpan(box, 2);
            var head = new TextBlock
            {
                Text = $"第 {row + 1} 行：{risk.Str("source")} → {risk.Str("target")}（{(enabled ? "启用" : "未启用")}）",
                TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true,
            };
            var effect = new TextBlock
            {
                Text = $"{risk.Str("effect")}　命中词：{risk.Str("matched")}", TextWrapping = TextWrapping.Wrap,
                Style = (Style)Application.Current.Resources["VrfMutedTextStyle"],
            };
            Grid.SetColumn(head, 1); Grid.SetColumn(effect, 1); Grid.SetRow(effect, 1);
            grid.Children.Add(box); grid.Children.Add(head); grid.Children.Add(effect);
            list.Children.Add(grid);
        }
        var dialog = CreateDialog(root, "这些规则的源文本包含常用词", close: "返回修改");
        void Refresh()
        {
            var closing = boxes.Count(b => b.Enabled && b.Box.IsChecked != true);
            var enabledRows = boxes.Count(b => b.Enabled);
            summary.Text = $"命中 {result.Int("risks_total")} 条风险规则，其中 {enabledRows - closing} 条保留启用，{closing} 条待关闭。"
                + "取消勾选可关闭规则，确认保存后生效。" + (result.Str("note").Length > 0 ? "\n" + result.Str("note") : string.Empty)
                + (result.Str("lexicon").Length > 0 ? $"\n词表：{result.Str("lexicon")}。" : string.Empty);
            dialog.PrimaryButtonText = closing > 0 ? "关闭并保存" : labels.Str("proceed", "仍然保存");
        }
        foreach (var item in boxes) { item.Box.Checked += (_, _) => Refresh(); item.Box.Unchecked += (_, _) => Refresh(); }
        var closeAll = new Button { Content = "关闭全部风险项", IsEnabled = canClose };
        closeAll.Click += (_, _) => { foreach (var item in boxes.Where(b => b.Enabled)) item.Box.IsChecked = false; };
        var restore = new Button { Content = "恢复原状态", IsEnabled = canClose };
        restore.Click += (_, _) => { foreach (var item in boxes.Where(b => b.Enabled)) item.Box.IsChecked = true; };
        var content = new StackPanel { Spacing = 10 };
        content.Children.Add(summary);
        content.Children.Add(new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8, Children = { closeAll, restore } });
        content.Children.Add(new ScrollViewer { Content = list, MaxHeight = 320, VerticalScrollBarVisibility = ScrollBarVisibility.Auto });
        dialog.Content = content;
        Refresh();
        var outcome = await dialog.ShowAsync();
        if (outcome != ContentDialogResult.Primary) return ("cancel", null);
        var disabled = boxes.Where(b => b.Enabled && b.Box.IsChecked != true).Select(b => b.Row).ToList();
        return disabled.Count > 0 ? ("disable", disabled) : ("proceed", null);
    }

    private static async Task<string> AskAsync(XamlRoot root, JsonElement result, IReadOnlyList<string> options)
    {
        var chosen = options.Where(o => o != "cancel").OrderBy(Rank).ToList();
        var text = new StringBuilder(result.Str("message"));
        foreach (var line in result.Strings("warnings")) text.AppendLine().Append("· ").Append(line);
        var conflicts = result.Strings("conflicts");
        if (conflicts.Count > 0)
        {
            text.AppendLine().AppendLine().Append("已存在的文件：");
            foreach (var path in conflicts.Take(6)) text.AppendLine().Append("· ").Append(path);
            if (conflicts.Count > 6) text.AppendLine().Append($"· …另有 {conflicts.Count - 6} 个");
        }
        if (result.Str("note").Length > 0) text.AppendLine().AppendLine().Append(result.Str("note"));
        var files = result.Strings("files");
        if (result.Str("message").Length == 0 && files.Count > 0) text.Append(string.Join("、", files.Take(8)));
        var dialog = CreateDialog(
            root,
            result.Str("kind") switch
            {
                "retranslate" => "整篇重译会替换现有译文",
                "config_changed" => "翻译配置已变化",
                "common_words" => "规则包含常用词",
                "submit" => "确认投稿",
                "fallback" => "官方来源不可用，是否使用兜底来源？",
                _ => conflicts.Count > 0 ? "导出文件已存在" : "请确认",
            },
            // A submit confirmation that carries "facts" is shown as a structured sheet (SubmitConfirmContent); anything else stays plain text.
            SubmitConfirmContent.TryBuild(result) ?? new ScrollViewer { Content = new TextBlock { Text = text.ToString().Trim(), TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true }, MaxHeight = 320 },
            close: OptionLabels["cancel"]);
        // The host may name its own option labels (for example "仍然保存" instead of the generic "继续").
        var labels = result.Obj("labels");
        string Label(string option) => labels.Str(option, result.Str("kind") == "submit" && option == "proceed" ? "确认投稿" : OptionLabels.GetValueOrDefault(option, option));
        if (chosen.Count > 0) dialog.PrimaryButtonText = Label(chosen[0]);
        if (chosen.Count > 1) dialog.SecondaryButtonText = Label(chosen[1]);
        var outcome = await dialog.ShowAsync();
        return outcome switch
        {
            ContentDialogResult.Primary when chosen.Count > 0 => chosen[0],
            ContentDialogResult.Secondary when chosen.Count > 1 => chosen[1],
            _ => "cancel",
        };
    }

    public static async Task<IReadOnlyList<string>> PickSrtFilesAsync()
    {
        var picker = new FileOpenPicker { SuggestedStartLocation = PickerLocationId.Desktop, ViewMode = PickerViewMode.List };
        picker.FileTypeFilter.Add(".srt");
        WinRT.Interop.InitializeWithWindow.Initialize(picker, WindowChrome.GetHandle(App.MainWindow!));
        var files = await picker.PickMultipleFilesAsync();
        return files is null ? Array.Empty<string>() : files.Select(file => file.Path).ToList();
    }

    /// <summary>Multi-file picker for the given extensions (".mp4" ...); an empty list shows every file.</summary>
    public static async Task<IReadOnlyList<string>> PickFilesAsync(params string[] extensions)
    {
        var picker = new FileOpenPicker { SuggestedStartLocation = PickerLocationId.Desktop, ViewMode = PickerViewMode.List };
        foreach (var extension in extensions.Length == 0 ? new[] { "*" } : extensions) picker.FileTypeFilter.Add(extension);
        WinRT.Interop.InitializeWithWindow.Initialize(picker, WindowChrome.GetHandle(App.MainWindow!));
        var files = await picker.PickMultipleFilesAsync();
        return files is null ? Array.Empty<string>() : files.Select(file => file.Path).ToList();
    }

    public static async Task<string?> PickFileAsync(params string[] extensions)
    {
        var picker = new FileOpenPicker { SuggestedStartLocation = PickerLocationId.Desktop, ViewMode = PickerViewMode.List };
        foreach (var extension in extensions.Length == 0 ? new[] { "*" } : extensions) picker.FileTypeFilter.Add(extension);
        WinRT.Interop.InitializeWithWindow.Initialize(picker, WindowChrome.GetHandle(App.MainWindow!));
        var file = await picker.PickSingleFileAsync();
        return file?.Path;
    }

    /// <summary>Shows a file in Explorer (or opens a folder). Failures are reported to the caller as text.</summary>
    public static string? Reveal(string path)
    {
        if (string.IsNullOrWhiteSpace(path)) return "没有可打开的路径。";
        try
        {
            var info = new System.Diagnostics.ProcessStartInfo("explorer.exe") { UseShellExecute = false };
            if (File.Exists(path)) info.Arguments = $"/select,\"{path}\"";
            else if (Directory.Exists(path)) info.Arguments = $"\"{path}\"";
            else
            {
                var parent = System.IO.Path.GetDirectoryName(path);
                if (parent is null || !Directory.Exists(parent)) return "文件或文件夹已不存在。";
                info.Arguments = $"\"{parent}\"";
            }
            System.Diagnostics.Process.Start(info);
            return null;
        }
        catch (Exception ex) { return $"无法打开资源管理器：{ex.Message}"; }
    }

    /// <summary>Asks where to save a JSON file. The host writes the file; this only returns the chosen path.</summary>
    public static async Task<string?> PickSaveJsonAsync(string suggestedName)
    {
        var picker = new FileSavePicker { SuggestedStartLocation = PickerLocationId.Desktop, SuggestedFileName = suggestedName };
        picker.FileTypeChoices.Add("JSON 文件", new List<string> { ".json" });
        WinRT.Interop.InitializeWithWindow.Initialize(picker, WindowChrome.GetHandle(App.MainWindow!));
        var file = await picker.PickSaveFileAsync();
        return file?.Path;
    }

    public static async Task<string?> PickFolderAsync()
    {
        var picker = new FolderPicker { SuggestedStartLocation = PickerLocationId.Desktop };
        picker.FileTypeFilter.Add("*");
        WinRT.Interop.InitializeWithWindow.Initialize(picker, WindowChrome.GetHandle(App.MainWindow!));
        var folder = await picker.PickSingleFolderAsync();
        return folder?.Path;
    }
}
