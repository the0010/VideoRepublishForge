using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// The fields of the settings page and the content of each route. All fields are created at once (they are cheap and the page measures every one of them for
/// "changed"), the visual cards of a route are assembled the first time the route is opened. A field only contributes to a save when the user changed it.
/// The groups, their order, the card titles, explanations, icons and control kinds follow the Qt page (gui/pages/settings_page.py, terms_page.py).
/// </summary>
public sealed partial class ProductSettingsPage
{
    private readonly List<SettingField> _settingFields = new();
    private readonly List<SettingField> _apiFields = new();
    private readonly SecretField _apiKey = new("api_key", "API 密钥");
    private readonly SecretField _backupKey = new("backup_api_key", "备用 API 密钥");

    private static readonly (string, string)[] Languages =
    {
        ("English", "English"), ("Simplified Chinese", "Simplified Chinese"), ("Traditional Chinese", "Traditional Chinese"),
        ("Japanese", "Japanese"), ("Korean", "Korean"), ("French", "French"), ("German", "German"),
        ("Spanish", "Spanish"), ("Russian", "Russian"), ("Portuguese", "Portuguese"),
    };

    /// <summary>The source language also offers Auto (detect), as the Qt combo does; any other language can be typed.</summary>
    private static readonly (string, string)[] SourceLanguages = new[] { ("Auto", "Auto") }.Concat(Languages).ToArray();

    /// <summary>The three request endpoints, worded like the Qt combo.</summary>
    private static readonly (string, string)[] Endpoints =
    {
        ("chat/completions", "自动补充 /v1/chat/completions"), ("responses", "自动补充 /v1/responses"), ("exact", "直接使用填写地址"),
    };

    private T Set<T>(T field) where T : SettingField
    {
        _settingFields.Add(field);
        field.Edited += () => OnFieldEdited(field);
        return field;
    }

    private T Api<T>(T field) where T : SettingField
    {
        _apiFields.Add(field);
        field.Edited += () => OnFieldEdited(field);
        return field;
    }

    private SettingField Lookup(string key) => _settingFields.Concat(_apiFields).First(field => field.Key == key);
    private FrameworkElement R(string key) => SettingLayout.Row(Lookup(key));

    private void CreateFields()
    {
        _apiKey.Edited += OnSecretEdited;
        _backupKey.Edited += OnSecretEdited;
        _apiKey.Committed += OnSecretCommitted;
        _backupKey.Committed += OnSecretCommitted;

        _theme = Set(new ChoiceField("theme", "界面主题", new[] { ("light", "浅色"), ("dark", "深色"), ("auto", "跟随系统") }) { Icon = "Brightness" });
        Set(new ToggleField("reduce_motion", "减少页面动态效果", "任务进度仍保持可见", "开启", "关闭") { Icon = "View" });
        CreateAppearanceFields();

        // Titles, explanations and icons are the Qt cards' (gui/pages/settings_page.py, terms_page.py); the ranges are the host's.
        Set(new ChoiceField("source_lang", "原文语言", SourceLanguages, editable: true) { Icon = "Globe" });
        Set(new ChoiceField("target_lang", "译文语言", Languages, editable: true) { Icon = "Globe" });
        Set(new ChoiceField("batch_mode_index", "字幕分批方式", new[] { ("0", "按预估 tokens"), ("1", "按字符数"), ("2", "按字幕条数") }) { Numeric = true, Icon = "BulletedList" });
        Set(new IntField("batch_limit", "每次请求的上限", 1, 100000, "批次越小越少漏译，请求次数越多", "条") { Icon = "Filter" });
        Set(new IntField("batch_thread_count", "同时 API 请求数", 1, 16, "所有字幕文件共用", "个请求") { Icon = "Play" });
        Set(new IntField("context_size", "附带的上下文条数", 0, 200, "前后各附带的字幕条数；0 为不附带", "条") { Icon = "Document" });
        Set(new ToggleField("auto_retry", "失败自动重试", null, "开启") { Icon = "Sync" });
        Set(new ToggleField("force_json", "要求模型返回 JSON", "关闭后按纯文本解析", "开启") { Icon = "Code" });
        Set(new ToggleField("skip_duplicate_subtitles", "跳过连续重复字幕", "只译代表字幕，其余复用译文", "开启") { Icon = "Sync" });
        Set(new IntField("duplicate_subtitle_threshold", "连续重复阈值", 1, 1000, "连续条数超过此值时触发", "条") { Icon = "Copy" });
        Set(new ToggleField("remove_terminal_period", "删除译文句末的句号", "仅删单个「。」或「.」，只影响新译字幕", "开启") { Icon = "Edit" });
        Set(new ToggleField("low_cost_mode", "低成本模式", "本地小模型不建议开启", "开启") { Icon = "Remove" });
        Set(new ChoiceField("context_revision", "重译紧邻的上文", new[] { ("disabled", "不重译"), ("force_all", "重译") }, help: "衔接更自然，输出量约翻倍") { Icon = "History" });
        Set(new ChoiceField("resume_config_change", "续译遇到配置变化时", new[] { ("ask", "每次询问"), ("continue", "总是继续"), ("retranslate", "先重译整篇") }) { Icon = "Refresh" });

        Set(new RadioChoiceField("preserve_model_linebreaks", "换行来源", new[] { ("false", "由系统排版"), ("true", "保留模型换行") }, boolMode: true, help: "保留模型换行时，下面两项不生效") { Icon = "Edit" });
        Set(new IntField("target_visual_chars", "每行目标字符数", 1, 200, "中日韩字符计 1，英文数字计 0.5", "字符") { Icon = "View" });
        Set(new IntField("hard_max_visual_chars", "每行最大字符数", 1, 200, "不小于目标字符数", "字符") { Icon = "View" });
        Set(new ChoiceField("preview_visible_lines", "预览行数", new[] { ("2", "紧凑（2 行）"), ("3", "标准（3 行）"), ("5", "宽松（5 行）") }, help: "双击字幕可查看全文") { Numeric = true, Icon = "View" });
        Set(new IntField("preview_font_size", "字号", 9, 24, "不影响导出的字幕", "px") { Icon = "FontSize" });
        _dictionaryField = Set(new DictionaryField("spell_dictionary_ids", "参与拼写判断的词典", "至少保留一套；英式英语需选英式词典") { Icon = "Library" });

        Set(new TextField("batch_output_dir", "批量输出目录", "源文件所在目录") { Icon = "Folder" });
        Set(new ToggleField("batch_auto_export", "翻译完成后自动导出", null, "开启") { Icon = "Save" });
        Set(new ToggleField("batch_pack_export", "按源文件名建子目录", "批量与自动导出时，译文与同名视频放入子目录", "开启") { Icon = "ZipFolder" });
        Set(new ToggleField("translate_filename", "使用视频投稿译名导出", "文件名为「译名_原文件名.srt」", "开启") { Icon = "Tag" });
        Set(new ToggleField("translation_resume_enabled", "保存翻译进度", "重启后可继续；关闭不删除已有断点", "开启") { Icon = "History" });
        CreateApiFields();
    }

    // ---- routes -------------------------------------------------------------------------------------------------------------------------

    private void RegisterRoutes()
    {
        _builders["api"] = BuildApiRoute;
        // Group order and membership follow the Qt page (_build_translate_tab: 语言, 分批与上下文, 请求, 重复字幕, 断点续译).
        _builders["translate"] = BuildTranslateRoute;
        _builders["postprocess"] = BuildPostprocessRoute;
        // Qt hides a group heading that repeats the route title ("导出" under 导出), so the heading goes here as well.
        _builders["output"] = BuildOutputRoute;
        _builders["appearance"] = BuildAppearanceRoute;
        _builders["appearance-material"] = BuildMaterialRoute;
    }

    private FrameworkElement BuildTranslateRoute()
    {
        // The unit of the request limit follows the batch mode (Qt: SPLIT_MODE_SUFFIXES); the threshold only applies while duplicates are skipped.
        var mode = (ChoiceField)Lookup("batch_mode_index");
        var limit = (IntField)Lookup("batch_limit");
        var skip = (ToggleField)Lookup("skip_duplicate_subtitles");
        var thresholdRow = R("duplicate_subtitle_threshold");
        void FollowMode() => limit.SetSuffix(mode.Value switch { "0" => "tokens", "1" => "字符", _ => "条" });
        void FollowSkip() => SettingLayout.SetEnabled(thresholdRow, skip.IsOn);
        mode.Edited += FollowMode;
        skip.Edited += FollowSkip;
        FollowMode();
        FollowSkip();
        return Page(
            SettingLayout.Section("语言", "", new[] { R("source_lang"), R("target_lang") }),
            SettingLayout.Section("分批与上下文", "", new[] { R("batch_mode_index"), R("batch_limit"), R("context_size"), R("context_revision") }),
            SettingLayout.Section("请求", "", new[] { R("batch_thread_count"), R("force_json"), R("auto_retry"), R("low_cost_mode") }),
            SettingLayout.Section("重复字幕", "", new[] { R("skip_duplicate_subtitles"), thresholdRow }),
            SettingLayout.Section("断点续译", "", new[] { R("translation_resume_enabled"), R("resume_config_change") }));
    }

    private FrameworkElement BuildOutputRoute()
    {
        var dir = (TextField)Lookup("batch_output_dir");
        if (dir.Editor is TextBox box) { box.IsReadOnly = true; box.Width = 300; }
        var pick = PageKit.Btn("选择...", async (_, _) => { var path = await HostUi.PickFolderAsync(); if (path is not null) dir.SetText(path); });
        return Page(WithoutHeading(SettingLayout.Section("导出", "", new FrameworkElement[]
        {
            SettingLayout.Row("批量输出目录", "", PageKit.Row(dir.Editor, pick), "Folder"),
            R("batch_auto_export"), R("batch_pack_export"), R("translate_filename"),
        })));
    }

    /// <summary>换行, 标点, 字幕检查 (检查字幕与人名 opens the check on the translation page; the dictionaries are the check group's second card). The two line-length cards do not apply while the model's own line breaks are kept.</summary>
    private FrameworkElement BuildPostprocessRoute()
    {
        var source = (RadioChoiceField)Lookup("preserve_model_linebreaks");
        var target = R("target_visual_chars");
        var hardMax = R("hard_max_visual_chars");
        void Follow()
        {
            var applies = !source.IsSecond;
            SettingLayout.SetEnabled(target, applies);
            SettingLayout.SetEnabled(hardMax, applies);
        }
        source.Edited += Follow;
        Follow();
        var check = PageKit.Btn("检查字幕与人名...", (_, _) => App.MainWindow?.OpenSubtitleCheck());
        return Page(
            SettingLayout.Section("换行", "", new[] { R("preserve_model_linebreaks"), target, hardMax }),
            SettingLayout.Section("标点", "", new[] { R("remove_terminal_period") }),
            SettingLayout.Section("字幕检查", "", new[]
            {
                SettingLayout.Row("检查当前字幕", "本地检查重复与拼写；再次点击停止", check, "Search"),
                R("spell_dictionary_ids"),
            }));
    }

    /// <summary>A section without its title line (the route title above it already says it).</summary>
    private static StackPanel WithoutHeading(StackPanel section)
    {
        section.Children.RemoveAt(0);
        return section;
    }

    private static FrameworkElement Page(params FrameworkElement[] sections)
    {
        var panel = new StackPanel { Spacing = 22, HorizontalAlignment = HorizontalAlignment.Stretch };
        foreach (var section in sections) panel.Children.Add(section);
        return panel;
    }
}
