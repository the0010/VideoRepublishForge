using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;
using Windows.ApplicationModel.DataTransfer;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// Qt-parity commands of the translation page (T01-T18): folder import, the file list's search and state filter and record management,
/// batch start / pause / append / priority, checkpoint and automatic-export status, the source-change and video-link rows of the open file, the
/// current-file path actions, the persistent export folder and switches, the display options, and the check dialog. Every state change goes
/// through the host; this file only sends commands and renders what the host reports.
/// </summary>
public sealed partial class TranslationWorkspacePage
{
    private string _stateFilter = "all";
    private string _lastCheckpointNotice = string.Empty;

    private void InitializeParity()
    {
        ApplyPreviewPreferences();
        ShowExportDir();
        Check.JumpRequested += JumpFromCheckAsync;
    }

    /// <summary>The files batch actions apply to: ticked and currently shown (not the list selection, which is the open file).</summary>
    private IReadOnlyList<WorkspaceDocument> CheckedDocuments() => DocumentSelection.BatchTargets(_shown, item => item.IsChecked);

    // ---- file list: search and state filter (T07) ---------------------------------------------------------
    private void BuildFilterMenu()
    {
        foreach (var (key, label) in DocumentLabels.Filters)
        {
            var item = new RadioMenuFlyoutItem { Text = label, GroupName = "state-filter", Tag = key, IsChecked = key == "all" };
            item.Click += (_, _) =>
            {
                _stateFilter = key;
                FilterButtonText.Text = label;
                ReapplyFilter();
            };
            FilterMenu.Items.Add(item);
        }
        FilterMenu.Items.Add(new MenuFlyoutSeparator());
        var restore = new MenuFlyoutItem { Text = "恢复已移除的记录…" };
        restore.Click += OnRestoreRecordsClick;
        FilterMenu.Items.Add(restore);
    }

    private void OnFileSearchChanged(object sender, TextChangedEventArgs e) => ReapplyFilter();

    private void ReapplyFilter()
    {
        var wasSuppressed = _suppressSelection;
        _suppressSelection = true;
        RefreshShown();
        DocumentList.SelectedItem = _current is not null && _shown.Contains(_current) ? _current : null;
        _suppressSelection = wasSuppressed;
        UpdateBatchBar();
        UpdateAvailability();
    }

    private void RefreshShown()
    {
        var query = (FileSearch.Text ?? string.Empty).Trim();
        var wanted = _documents.Where(item =>
            (query.Length == 0 || item.Title.Contains(query, StringComparison.OrdinalIgnoreCase) || item.Path.Contains(query, StringComparison.OrdinalIgnoreCase))
            && DocumentLabels.Matches(_stateFilter, item.State)).ToList();
        foreach (var gone in _shown.Where(item => !wanted.Contains(item)).ToList()) _shown.Remove(gone);
        for (var index = 0; index < wanted.Count; index++)
        {
            if (index < _shown.Count && _shown[index] == wanted[index]) continue;
            var existing = _shown.IndexOf(wanted[index]);
            if (existing >= 0) _shown.Move(existing, index);
            else _shown.Insert(index, wanted[index]);
        }
        var hidden = _documents.Count > 0 && _shown.Count == 0;
        EmptyFiles.Visibility = hidden ? Visibility.Visible : Visibility.Collapsed;
        UpdateBatchBar();
    }

    /// <summary>The open file's name and the rows about it: source changed / missing (T14) and the video link (T15); also the count on the drawer button.</summary>
    private void ShowDocumentInfo()
    {
        var document = _current;
        TitleText.Text = document?.Display ?? string.Empty;
        ToolTipService.SetToolTip(TitleText, document?.Path ?? string.Empty);
        FilesToggleText.Text = $"文件（{_documents.Count}）";
        UpdateBatchBar();
        var source = document?.SourceState is "changed" or "missing";
        SourceBar.IsOpen = source;
        KeepSavedButton.Visibility = ReloadSourceButton.Visibility = document?.SourceState == "changed" ? Visibility.Visible : Visibility.Collapsed;
        SourceBar.Message = document?.SourceState switch
        {
            "changed" => "原 SRT 文件在上次保存后已变化。请选择继续使用已保存的工作文档，或重新读取文件（保留仍然匹配的译文）。",
            "missing" => "原 SRT 文件已找不到；译文仍可编辑和导出。",
            _ => string.Empty,
        };
        var state = document?.VideoState ?? string.Empty;
        LinkButton.Visibility = state is "pending" or "linked" or "ambiguous" or "not_found" or "incomplete" or "error" ? Visibility.Visible : Visibility.Collapsed;
        LinkText.Text = state switch
        {
            "pending" => "查找视频中…", "linked" => "已关联视频", "ambiguous" => "待选视频", "not_found" => "未找到视频",
            "incomplete" => "视频查找未完成", "error" => "视频查找失败", _ => string.Empty,
        };
        ToolTipService.SetToolTip(LinkButton, document is null ? string.Empty : state == "linked" ? document.VideoPath : LinkText.Text);
    }

    /// <summary>The video link capsule's menu: the state in words, the candidates (one checked when linked) and "重新查找视频".</summary>
    private void OnLinkMenuOpening(object? sender, object e)
    {
        LinkMenu.Items.Clear();
        var document = _current;
        if (document is null) return;
        var status = document.VideoState switch
        {
            "pending" => "正在查找同名视频…",
            "linked" => $"已关联：{System.IO.Path.GetFileName(document.VideoPath)}（导出译文后会通知视频投稿）",
            "ambiguous" => "找到多个同名视频，请选择要关联的一个：",
            "not_found" => "没有找到同名视频。",
            "incomplete" => "视频查找未完成（目录无法完整读取）。",
            _ => "视频查找失败。",
        };
        LinkMenu.Items.Add(new MenuFlyoutItem { Text = status, IsEnabled = false });
        if (document.VideoState == "linked" && document.VideoPath.Length > 0)
            LinkMenu.Items.Add(new MenuFlyoutItem { Text = document.VideoPath, IsEnabled = false });
        if (document.VideoCandidates.Count > 0) LinkMenu.Items.Add(new MenuFlyoutSeparator());
        foreach (var path in document.VideoCandidates)
        {
            var item = new RadioMenuFlyoutItem { Text = path, GroupName = "video-candidates", IsChecked = path == document.VideoPath, IsEnabled = !_busy };
            item.Click += async (_, _) => await LinkVideoAsync(path);
            LinkMenu.Items.Add(item);
        }
        LinkMenu.Items.Add(new MenuFlyoutSeparator());
        var relink = new MenuFlyoutItem { Text = "重新查找视频", IsEnabled = !_busy };
        relink.Click += OnRelinkClick;
        LinkMenu.Items.Add(relink);
    }

    private async Task LinkVideoAsync(string path)
    {
        if (_current is null) return;
        var id = _current.Id;
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("documents.link_video", new { document_id = id, video_path = path }, mutation: true);
            ApplySummary(result.Obj("document"));
        });
    }

    private async void OnRelinkClick(object sender, RoutedEventArgs e)
    {
        if (_current is null) return;
        var id = _current.Id;
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("documents.relink_video", new { document_id = id }, mutation: true);
            ApplySummary(result.Obj("document"));
        });
    }

    // ---- source identity (T14) --------------------------------------------------------------------------------
    private async void OnKeepSavedClick(object sender, RoutedEventArgs e) => await ResolveSourceAsync("keep_saved");

    private async void OnReloadSourceClick(object sender, RoutedEventArgs e)
    {
        if (_current is null) return;
        if (!await PageKit.ConfirmAsync(XamlRoot, "重新读取源文件？",
                "将用磁盘上的 SRT 内容替换工作文档；只保留时间码与原文都没变的行的译文，其余行需要重新翻译，撤销历史会清空。", "重新读取")) return;
        await ResolveSourceAsync("reload");
    }

    private async Task ResolveSourceAsync(string choice)
    {
        var document = _current;
        if (document is null) return;
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("documents.resolve_source", new { document_id = document.Id, choice }, mutation: true);
            ApplySummary(result.Obj("document"));
            if (choice == "reload")
            {
                foreach (var key in _drafts.Keys.Where(key => key.Document == document.Id).ToList()) _drafts.Remove(key);
                await LoadRowsAsync();
                ShowNotice($"已重新读取文件，保留了 {result.Int("carried_translations")} 行译文。", InfoBarSeverity.Success);
            }
            else ShowNotice("已继续使用已保存的工作文档。", InfoBarSeverity.Success);
        });
    }

    // ---- import folder (T01) ------------------------------------------------------------------------------------
    private async void OnAddFolderClick(object sender, RoutedEventArgs e)
    {
        string? folder;
        try { folder = await HostUi.PickFolderAsync(); }
        catch (Exception ex) { ShowNotice($"无法打开文件夹选择器：{ex.Message}", InfoBarSeverity.Error); return; }
        if (folder is not null) await ImportFolderAsync(folder);
    }

    private async Task ImportFolderAsync(string folder)
    {
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("documents.import_folder", new { path = folder }, mutation: true, timeout: TimeSpan.FromSeconds(60));
            ApplyDocuments(result.Items("documents"), result.Str("active_document_id"));
            var skipped = result.Items("skipped").Count;
            var imported = result.Items("imported").Count;
            var more = result.Bool("truncated") ? $"（文件夹内共有 {result.Int("found")} 个，一次最多添加 100 个，其余请再次添加）" : string.Empty;
            ShowNotice($"已从文件夹添加 {imported} 个字幕文件{(skipped > 0 ? $"，{skipped} 个未添加（已在列表中或无法读取）" : string.Empty)}。{more}",
                imported == 0 ? InfoBarSeverity.Warning : InfoBarSeverity.Success);
            await LoadRowsAsync();
        });
    }

    // ---- bulk file actions and records (T07) ---------------------------------------------------------------------------
    private async void OnStartSelectedClick(object sender, RoutedEventArgs e) => await StartCheckedAsync();

    private async Task StartCheckedAsync()
    {
        var ids = CheckedDocuments().Select(item => item.Id).ToList();
        if (ids.Count == 0 || !CommitDraftsFirst()) return;
        await RunAsync(async () =>
        {
            var result = await HostUi.RequestWithDecisionsAsync(XamlRoot, "translation.start", decision => HostUi.Args(
                ("scope", "documents"), ("mode", "continue"), ("document_ids", ids), ("decision_id", decision)));
            if (result is null) { ShowNotice("已取消，未做任何改动。", InfoBarSeverity.Informational); return; }
            ApplyTask(result.Value.Obj("task"));
            HideNotice();
        });
    }

    private async void OnExportSelectedClick(object sender, RoutedEventArgs e)
    {
        var ids = CheckedDocuments().Select(item => item.Id).ToList();
        if (ids.Count == 0) { ShowNotice("请先勾选要导出的文件。", InfoBarSeverity.Warning); return; }
        if (!CommitDraftsFirst()) return;
        await RunAsync(async () =>
        {
            var result = await HostUi.RequestWithDecisionsAsync(XamlRoot, "documents.export", decision => HostUi.Args(
                ("document_ids", ids), ("mode", "translated"), ("output_dir", _exportDir), ("decision_id", decision)), timeout: LongCommand);
            if (result is null) { ShowNotice("已取消导出，未写入任何文件。", InfoBarSeverity.Informational); return; }
            var failed = result.Value.Items("failed");
            ShowNotice(failed.Count > 0 ? $"{failed.Count} 个文件导出失败：{failed[0].Str("message")}"
                : $"已导出 {result.Value.Items("files").Count} 个文件{(result.Value.Bool("packaged") ? "（已按源文件名建子目录并归拢同名文件）" : string.Empty)}。",
                failed.Count > 0 ? InfoBarSeverity.Error : InfoBarSeverity.Success);
            var list = await App.Bridge!.RequestAsync("documents.list", new { });
            ApplyDocuments(list.Items("documents"), list.Str("active_document_id"));
        });
    }

    private async Task RemoveAsync(IReadOnlyList<WorkspaceDocument> selected, bool discard)
    {
        if (selected.Count == 0) return;
        var translated = selected.Sum(item => item.TranslatedCount);
        if (discard || translated > 0)
        {
            var text = discard
                ? "将彻底删除所选文件的记录和已保存的译文断点，之后无法恢复；不会删除或修改磁盘上的 SRT 文件。"
                : "只会从列表中移除，不会删除或修改磁盘上的 SRT 文件；移除后可以用文件列表“筛选”菜单里的“恢复已移除的记录”找回（含已保存的译文）。";
            if (!await PageKit.ConfirmAsync(XamlRoot, discard ? $"删除 {selected.Count} 个文件的记录和断点？" : $"移除 {selected.Count} 个文件的记录？", text, discard ? "删除" : "移除")) return;
        }
        var targets = selected.ToList();
        await RunAsync(async () =>
        {
            JsonElement last = default;
            foreach (var document in targets)
            {
                foreach (var key in _drafts.Keys.Where(key => key.Document == document.Id).ToList()) _drafts.Remove(key);
                last = await App.Bridge!.RequestAsync("documents.close", new { document_id = document.Id, discard }, mutation: true);
            }
            _current = null;
            ApplyDocuments(last.Items("documents"), last.Str("active_document_id"));
            await LoadRowsAsync();
            ShowNotice(discard ? "已删除所选记录和断点。" : $"已移除 {targets.Count} 个记录，可从文件列表“筛选”菜单里的“恢复已移除的记录”找回。", InfoBarSeverity.Informational);
        });
    }

    private async void OnDeleteRecordsClick(object sender, RoutedEventArgs e) => await RemoveAsync(CheckedDocuments(), discard: true);

    private async void OnClearFinishedClick(object sender, RoutedEventArgs e)
    {
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("documents.clear_finished", new { }, mutation: true);
            _current = null;
            ApplyDocuments(result.Items("documents"), result.Str("active_document_id"));
            await LoadRowsAsync();
            ShowNotice(result.Strings("closed").Count == 0 ? "没有已全部翻译完成的文件。" : $"已清理 {result.Strings("closed").Count} 个已完成的文件（可恢复）。", InfoBarSeverity.Informational);
        });
    }

    private async void OnRestoreRecordsClick(object sender, RoutedEventArgs e)
    {
        JsonElement records;
        try { records = (await App.Bridge!.RequestAsync("documents.records", new { })).Clone(); }
        catch (Exception ex) { ShowNotice($"读取记录失败：{HostUi.Describe(ex)}", InfoBarSeverity.Error); return; }
        var items = records.Items("records");
        if (items.Count == 0) { ShowNotice("没有可恢复的已移除记录。", InfoBarSeverity.Informational); return; }
        var list = new ListView { SelectionMode = ListViewSelectionMode.Extended, MaxHeight = 320 };
        foreach (var item in items) list.Items.Add($"{item.Str("title")}　已译 {item.Int("translated_count")} / {item.Int("row_count")}");
        var dialog = HostUi.CreateDialog(XamlRoot, "恢复已移除的记录", list, primary: "恢复所选", close: "取消");
        if (await dialog.ShowAsync() != ContentDialogResult.Primary) return;
        var chosen = list.SelectedIndexes();
        if (chosen.Count == 0) return;
        await RunAsync(async () =>
        {
            var restored = 0;
            JsonElement last = default;
            foreach (var index in chosen)
            {
                try
                {
                    last = await App.Bridge!.RequestAsync("documents.restore_record", new { record_id = items[index].Str("record_id") }, mutation: true);
                    restored++;
                }
                catch (BridgeProtocolException ex) { ShowNotice(ex.Message, InfoBarSeverity.Warning); }
            }
            if (restored > 0)
            {
                ApplyDocuments(last.Items("documents"), last.Str("active_document_id"));
                await LoadRowsAsync();
                ShowNotice($"已恢复 {restored} 个记录。", InfoBarSeverity.Success);
            }
        });
    }

    // ---- live run controls (T08/T09/T07 pause) --------------------------------------------------------------------------
    private async void OnAppendClick(object sender, RoutedEventArgs e)
    {
        var ids = CheckedDocuments().Select(item => item.Id).ToList();
        if (ids.Count == 0) return;
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("translation.append", new { document_ids = ids }, mutation: true);
            ApplyTask(result.Obj("task"));
            var skipped = result.Items("skipped");
            var reasons = skipped.Select(item => item.Str("reason") switch
            {
                "already_in_run" => "已在任务中", "paused" => "已暂停（本次任务结束后再继续）", "nothing_to_translate" => "没有需要翻译的行", _ => "队列已关闭",
            }).Distinct();
            ShowNotice($"已追加 {result.Strings("added").Count} 个文件到运行中的任务{(skipped.Count > 0 ? $"；{skipped.Count} 个未追加：{string.Join("、", reasons)}" : string.Empty)}。",
                result.Strings("added").Count > 0 ? InfoBarSeverity.Success : InfoBarSeverity.Warning);
        });
    }

    private async void OnPrioritizeClick(object sender, RoutedEventArgs e)
    {
        if (_current is null) return;
        var id = _current.Id;
        await RunAsync(async () =>
        {
            ApplyTask((await App.Bridge!.RequestAsync("translation.prioritize", new { document_id = id }, mutation: true)).Obj("task"));
            ShowNotice("已把当前文件调到队列最前，轮到它时优先翻译。", InfoBarSeverity.Success);
        });
    }

    /// <summary>Pausing files of a running task is an interrupt like stopping: it does not wait behind the page's busy gate.</summary>
    private async void OnPauseClick(object sender, RoutedEventArgs e)
    {
        var ids = CheckedDocuments().Select(item => item.Id).ToList();
        if (ids.Count == 0) return;
        await PageKit.RunImmediate(async () =>
        {
            var result = await App.Bridge!.RequestAsync("translation.pause", new { document_ids = ids }, mutation: true);
            ApplyTask(result.Obj("task"));
            ShowNotice($"已请求暂停 {result.Int("paused")} 个文件；其余文件继续。暂停的文件可在任务结束后用“继续”接着翻译。", InfoBarSeverity.Informational);
        }, message => ShowNotice(message, InfoBarSeverity.Error), "暂停未完成");
    }

    private async Task RetryCheckpointAsync() =>
        await RunAsync(async () =>
        {
            var result = await App.Bridge!.RequestAsync("translation.retry_checkpoint", new { }, mutation: true);
            var ok = result.Obj("checkpoint").Bool("ok");
            ShowNotice(ok ? "翻译进度已保存。" : "保存仍失败，请检查磁盘空间或权限。", ok ? InfoBarSeverity.Success : InfoBarSeverity.Error);
        });

    /// <summary>Checkpoint and automatic-export status: a muted second line of the status bar; a failed checkpoint is a notice with the retry button.</summary>
    private void ApplyTaskExtras(JsonElement task)
    {
        var parts = new List<string>();
        var checkpoint = task.Obj("checkpoint");
        if (checkpoint.ValueKind == JsonValueKind.Object)
        {
            var enabled = checkpoint.Bool("enabled");
            var ok = checkpoint.Bool("ok", true);
            if (!enabled) parts.Add("“保存翻译进度”已关闭：本次进度只在正常关闭或停止时保存。");
            else if (ok) parts.Add($"翻译进度已保存（检查点 {checkpoint.Int("saved")} 次）。");
            else
            {
                var message = checkpoint.Str("message");
                parts.Add(message);
                if (message != _lastCheckpointNotice)
                {
                    _lastCheckpointNotice = message;
                    App.MainWindow?.Notifier.Post("translation.checkpoint", NoticeSeverity.Error, message, "翻译进度未能保存", "重试保存进度", () => _ = RetryCheckpointAsync());
                }
            }
            if (ok) { _lastCheckpointNotice = string.Empty; App.MainWindow?.Notifier.Dismiss("translation.checkpoint"); }
        }
        var exports = task.Items("exports");
        if (exports.Count > 0) parts.Add(string.Join("；", exports.TakeLast(2).Select(item => item.Bool("ok") ? $"已自动导出：{item.Str("path")}" : item.Str("message"))));
        StatusBar.Detail = string.Join("　", parts.Where(text => text.Length > 0));
    }

    // ---- current file actions (T17) ---------------------------------------------------------------------------------------
    private void OnCopyPathClick(object sender, RoutedEventArgs e)
    {
        if (_current is null || _current.Path.Length == 0) return;
        try
        {
            var package = new DataPackage();
            package.SetText(_current.Path);
            Clipboard.SetContent(package);
            ShowNotice("已复制当前字幕的完整路径。", InfoBarSeverity.Success);
        }
        catch (Exception ex) { ShowNotice($"无法写入剪贴板：{ex.Message}", InfoBarSeverity.Error); }
    }

    private void OnOpenFolderClick(object sender, RoutedEventArgs e)
    {
        if (_current is null) return;
        var problem = HostUi.Reveal(_current.Path);
        if (problem is not null) ShowNotice(problem, InfoBarSeverity.Warning);
    }

    // ---- export and the persistent export folder (T10-T13, T18) -------------------------------------------------------------
    private async void OnExportTranslatedClick(object sender, RoutedEventArgs e) => await ExportAsync("translated", false);
    private async void OnExportBilingualClick(object sender, RoutedEventArgs e) => await ExportAsync("bilingual", false);
    private async void OnExportOriginalClick(object sender, RoutedEventArgs e) => await ExportAsync("original", false);
    private async void OnExportAllClick(object sender, RoutedEventArgs e) => await ExportAsync("translated", true);

    private void OnUseSourceFolderClick(object sender, RoutedEventArgs e) => SetExportDir(string.Empty);

    private async void OnChooseFolderClick(object sender, RoutedEventArgs e)
    {
        try
        {
            var folder = await HostUi.PickFolderAsync();
            if (folder is not null) SetExportDir(folder);
        }
        catch (Exception ex) { ShowNotice($"无法打开文件夹选择器：{ex.Message}", InfoBarSeverity.Error); }
    }

    private void SetExportDir(string path)
    {
        _exportDir = path;
        ShowExportDir();
        _ = PersistExportDirAsync(path);
    }

    /// <summary>
    /// The menu entry keeps its fixed text "导出目录": a path as the text has no length limit. The full path is the tool tip and the screen-reader
    /// help text; the first line inside the entry shows a shortened path.
    /// </summary>
    private void ShowExportDir()
    {
        var text = _exportDir.Length == 0 ? "导出目录：原文件所在目录" : $"导出目录：{_exportDir}";
        ToolTipService.SetToolTip(FolderButton, text);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetHelpText(FolderButton, text);
        FolderCurrentItem.Text = _exportDir.Length == 0 ? "当前：原文件所在目录" : $"当前：{ShortenMiddle(_exportDir, 44)}";
    }

    private static string ShortenMiddle(string text, int limit) =>
        text.Length <= limit ? text : text[..(limit / 2 - 1)] + "…" + text[^(limit / 2)..];

    private async Task ExportAsync(string mode, bool all)
    {
        if (!CommitDraftsFirst()) return;
        var ids = all ? _documents.Select(item => item.Id).ToList() : _current is null ? new List<string>() : new List<string> { _current.Id };
        if (ids.Count == 0) { ShowNotice("请先添加并选择要导出的字幕文件。", InfoBarSeverity.Warning); return; }
        await RunAsync(async () =>
        {
            var result = await HostUi.RequestWithDecisionsAsync(XamlRoot, "documents.export", decision => HostUi.Args(
                ("document_ids", ids), ("mode", mode), ("output_dir", _exportDir), ("decision_id", decision)), timeout: LongCommand);
            if (result is null) { ShowNotice("已取消导出，未写入任何文件。", InfoBarSeverity.Informational); return; }
            var files = result.Value.Items("files");
            var failed = result.Value.Items("failed");
            if (failed.Count > 0)
                ShowNotice($"{failed.Count} 个文件导出失败：{failed[0].Str("message")}", InfoBarSeverity.Error);
            else
                ShowNotice($"已导出 {files.Count} 个文件：{string.Join("；", files.Take(3).Select(file => file.Str("path")))}", InfoBarSeverity.Success);
            var list = await App.Bridge!.RequestAsync("documents.list", new { });
            ApplyDocuments(list.Items("documents"), list.Str("active_document_id"));
        });
    }

    private async Task LoadParitySettingsAsync()
    {
        try
        {
            if (App.BridgeBootstrap is not null) await App.BridgeBootstrap;
            var settings = await HostSettings.GetAsync();
            _exportDir = settings.Str("batch_output_dir");
            ShowExportDir();
        }
        catch (Exception)
        {
            // The export folder is a convenience; the page works with the source folder.
        }
    }

    private async Task PersistExportDirAsync(string path)
    {
        try { await HostSettings.UpdateAsync(new Dictionary<string, object?> { ["batch_output_dir"] = path }); }
        catch (Exception ex) { ShowNotice($"导出目录本次有效，但未能保存为默认值：{HostUi.Describe(ex)}", InfoBarSeverity.Warning); }
    }

    private void OnOptionsClick(object sender, RoutedEventArgs e) => App.MainWindow?.NavigateToSettings("output");

    // ---- display options: density and font size (W05) ------------------------------------------------------------------------
    private void OnDisplayFlyoutOpening(object? sender, object e)
    {
        DensityBox.SelectedIndex = Appearance.PreviewLines switch { 2 => 0, 5 => 2, _ => 1 };
        FontSizeBox.Value = Appearance.PreviewFontSize;
    }

    private async void OnDisplayApplyClick(object sender, RoutedEventArgs e)
    {
        var lines = int.TryParse((DensityBox.SelectedItem as ComboBoxItem)?.Tag as string, out var parsed) ? parsed : 3;
        var size = double.IsNaN(FontSizeBox.Value) ? Appearance.PreviewFontSize : (int)Math.Round(FontSizeBox.Value);
        DisplayFlyout.Hide();
        try
        {
            // Saved like any setting; HostSettings applies the new values to the open table at once.
            await HostSettings.UpdateAsync(new Dictionary<string, object?> { ["preview_visible_lines"] = lines, ["preview_font_size"] = size });
        }
        catch (Exception ex) { ShowNotice($"保存显示选项失败：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
    }

    // ---- subtitle check dialog (T04-T06) -----------------------------------------------------------------------------------------
    /// <summary>
    /// The check dialog is a modal layer of this page (Qt: a modal dialog). The check itself opens dialogs (the common-word decision, the
    /// dictionary picker), which a ContentDialog host could not nest, so the layer is part of the page and the real dialogs open over it.
    /// </summary>
    private bool IsCheckOpen => CheckOverlay.Visibility == Visibility.Visible;

    /// <summary>Opens the check from the settings page; without an open file it says what is missing instead of doing nothing.</summary>
    internal void RequestCheck()
    {
        if (_current is null) { ShowNotice("请先在翻译页打开一个字幕文件，再检查字幕与人名。", InfoBarSeverity.Informational); return; }
        OnCheckClick(this, new RoutedEventArgs());
    }

    private async void OnCheckClick(object sender, RoutedEventArgs e)
    {
        if (IsCheckOpen) { CloseCheckPanel(); return; }
        var document = _current;
        if (document is null || !CommitDraftsFirst()) return;
        CheckOverlay.Visibility = Visibility.Visible;
        UpdateAvailability();
        Check.FocusFirst();
        try { await Check.OpenAsync(document.Id, document.Display); }
        catch (Exception ex) { ShowNotice($"字幕检查对话框出错：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
    }

    private void CloseCheckPanel()
    {
        if (!IsCheckOpen) return;
        CheckOverlay.Visibility = Visibility.Collapsed;
        UpdateAvailability();
        if (MoreRowsButton.IsEnabled) MoreRowsButton.Focus(FocusState.Programmatic);
    }

    private void OnCheckCloseRequested() => CloseCheckPanel();

    private void OnCheckScrollSizeChanged(object sender, SizeChangedEventArgs e) =>
        Check.MinHeight = Math.Max(0, e.NewSize.Height);   // the result lists take the room the dialog has; a taller form scrolls

    private void ApplyCheckState(JsonElement payload)
    {
        if (IsCheckOpen) Check.Apply(payload);
    }

    /// <summary>"跳到该行": the dialog covers the table, so it closes and the row is shown (the result stays in the host and opens again with the check).</summary>
    private async Task JumpFromCheckAsync(int number)
    {
        CloseCheckPanel();
        await JumpToRowAsync(number);
    }
}

internal static class ListViewSelectionExtensions
{
    /// <summary>Indexes of the selected items of a list, in list order.</summary>
    public static List<int> SelectedIndexes(this ListView list) =>
        list.SelectedRanges.SelectMany(range => Enumerable.Range(range.FirstIndex, (int)range.Length)).ToList();
}
