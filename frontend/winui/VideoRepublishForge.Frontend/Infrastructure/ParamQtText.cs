namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// The wording of the parameter rows exactly as the Qt pages have it (gui/pages/whisper_transcribe_page.py, gui/components/speech_backend_settings.py): the label of the
/// row, the explanation shown under a Qt "SettingForm" row (<see cref="Hint"/>), the tool tip of a plain "QFormLayout" row (<see cref="Tip"/>), the placeholder and the
/// button text of a path row. The host's table (speech_params.py) stays the authority for keys, ranges and validation; it words its labels with the unit in brackets
/// ("最短语音段（毫秒）"), the Qt page puts the unit into the tool tip, so the page shows the Qt words.
/// </summary>
internal static class ParamQtText
{
    internal sealed record Text(string Label, string? Hint = null, string? Tip = null, string? Placeholder = null, string? Pick = null, bool ReadOnly = false);

    private static Text F(string label, string tip) => new(label + ":", Tip: tip);
    private static Text C(string label, string tip) => new(label, Tip: tip);
    private static Text T(string label, string placeholder, string tip) => new(label + ":", Tip: tip, Placeholder: placeholder);

    private static readonly Dictionary<string, Text> Map = new()
    {
        // VAD 分段
        ["vad_min_speech_duration_ms"] = F("最短语音段", "短于此时长的语音段将被丢弃（毫秒）。"),
        ["vad_min_silence_duration_ms"] = F("最短静音", "达到此时长的静音将切分语音段（毫秒）。"),
        ["vad_max_speech_duration_s"] = F("最长语音段", "超过此时长时强制切分（秒）。"),
        ["vad_speech_pad_ms"] = F("语音填充", "每个语音段前后的扩展时长（毫秒）。"),
        ["vad_samples_overlap"] = F("片段重叠（秒）", "相邻 VAD 片段的音频重叠时长；0.10 表示 100 毫秒。"),
        // 计算与分段
        ["threads"] = F("计算线程", "whisper-cli 计算线程数。"),
        ["processors"] = F("处理器数", "whisper-cli 并行处理器数。"),
        ["offset_t"] = F("时间偏移", "从指定毫秒位置开始处理音频。"),
        ["offset_n"] = F("段索引偏移", "输出字幕的起始段索引偏移。"),
        ["duration"] = F("处理时长", "要处理的音频时长（毫秒），0 表示全部。"),
        ["max_context"] = F("最大上下文", "保留的文本上下文 token 数，-1 表示不限制。"),
        ["max_len"] = F("最大段长", "单个字幕段的最大字符数，0 表示不限制。"),
        ["split_on_word"] = C("按词切分", "按词而非 token 切分字幕段。"),
        ["no_gpu"] = C("禁用 GPU", "仅使用 CPU 进行转录。"),
        // 解码
        ["best_of"] = F("最佳候选数", "解码时保留的最佳候选数。"),
        ["beam_size"] = F("束搜索宽度", "Beam search 的宽度。"),
        ["audio_ctx"] = F("音频上下文", "音频上下文大小，0 表示全部。"),
        ["word_thold"] = F("词时间戳阈值", "词时间戳概率阈值。"),
        ["entropy_thold"] = F("熵阈值", "解码失败的熵阈值。"),
        ["logprob_thold"] = F("对数概率阈值", "解码失败的对数概率阈值。"),
        ["no_speech_thold"] = F("无语音阈值", "判定无语音的阈值。"),
        ["temperature"] = F("采样温度", "采样温度，范围 0 至 1。"),
        ["temperature_inc"] = F("温度增量", "温度回退增量，范围 0 至 1。"),
        ["grammar_penalty"] = F("语法惩罚", "非语法 token 的 logits 缩放值。"),
        // 识别与输出
        ["diarize"] = C("双声道说话人区分", "按立体声左右声道区分两名说话人。"),
        ["tinydiarize"] = C("启用 tinydiarize", "需要兼容的 tdrz 模型。"),
        ["no_fallback"] = C("禁用温度回退", "解码失败时不尝试提高温度。"),
        ["output_words"] = C("输出 karaoke 脚本", "会额外生成 karaoke 相关输出。"),
        ["no_timestamps"] = C("不输出时间戳", "会生成不含时间戳的文本，不适用于常规字幕。"),
        ["detect_language"] = C("仅检测语言后退出", "不会生成常规字幕文件。"),
        ["flash_attn"] = C("启用 Flash Attention", "启用注意力计算加速；未勾选时使用转录工具的默认设置。"),
        ["suppress_nst"] = C("抑制非语音 token", "抑制非语音 token。"),
        // 日志与诊断
        ["debug_mode"] = C("调试模式", "输出 log_mel 等调试数据。"),
        ["no_prints"] = C("精简日志", "仅保留转录结果，隐藏常规运行信息。"),
        ["print_special"] = C("打印特殊 token", "在日志中打印特殊 token。"),
        ["print_colors"] = C("彩色日志", "在日志中使用 ANSI 颜色。"),
        ["print_confidence"] = C("显示识别置信度", "在日志中显示识别结果的置信度。"),
        ["log_score"] = C("记录解码分数", "在日志中记录 token 的最佳解码分数。"),
        ["print_progress"] = C("显示转录进度", "进度会显示在队列项目上。"),
        // 提示、路径与语法
        ["font_path"] = T("Karaoke 字体", "等宽字体路径", "生成 karaoke 脚本时使用的等宽字体路径。"),
        ["prompt"] = T("初始提示", "用于引导识别的文本", "提供词汇、背景或示例以辅助识别；长度上限为模型文本上下文的一半。"),
        ["ov_e_device"] = T("OpenVINO 设备", "CPU", "OpenVINO 编码推理设备名称。"),
        ["dtw"] = T("DTW 模型", "token 级时间戳模型名", "启用 token 级时间戳计算。"),
        ["suppress_regex"] = T("抑制正则", "匹配需抑制 token 的正则", "匹配到的 token 会被抑制。"),
        ["grammar"] = T("GBNF 语法", "语法文本或路径", "用于引导解码的 GBNF 语法。"),
        ["grammar_rule"] = T("顶层规则", "默认顶层规则名", "GBNF 的顶层规则名。"),
        // 质量处理 / 自动导入 (laid out in one line by the page; the words are the Qt check boxes')
        ["vad_model"] = new("VAD 模型:", Placeholder: "Silero 模型；留空自动探测", Pick: "浏览..."),
        ["repair_enabled"] = C("启用 SRT 时间戳修复", string.Empty),
        ["remove_punctuation_only_cues"] = C("删除仅含标点的字幕", "删除只有一行标点符号的字幕，并重新编号；仅适用于 SRT。"),
        ["remove_trailing_period"] = C("删除字幕句末句号", "删除每条字幕末尾的单个「。」或「.」，保留其他标点；仅适用于 SRT。"),
        ["duplicate_warning_enabled"] = C("检查连续重复字幕并暂停自动导入", string.Empty),
        ["duplicate_warning_threshold"] = new("重复阈值", Tip: "连续相同文本超过阈值时保留输出文件并暂停该文件的自动导入；例如设为 10 时，连续 11 条或更多相同字幕会触发警告。"),
        // Qwen 分段与高级参数 (a Qt "SettingForm": the explanation is shown under the row)
        ["qwen_target_seconds"] = new("目标片段秒数", Hint: "单位秒；上限 30，截断时只细分失败片段", Tip: "默认 20 秒，最大窗口 30 秒；完整覆盖音轨，截断时仅细分失败段。"),
        ["qwen_max_seconds"] = new("最大片段秒数", Hint: "最多 30 秒；同步限制目标片段时长"),
        ["qwen_line_chars"] = new("字幕每行字符", Hint: "只在真实对齐单位间分行", Tip: "默认每行 42、每条最多 84 字符；只在真实对齐单位之间分行或分条。"),
        ["qwen_max_chars"] = new("每条字幕字符", Hint: "单个模型对齐单位可能超过此值", Tip: "单个不可再分的模型对齐单位可能超过此值；不按字数猜测时间。"),
        ["qwen_pause_ms"] = new("停顿分条毫秒", Hint: "按模型停顿分条；文本任务沿用原文"),
        ["qwen_max_batch"] = new("推理批大小", Hint: "0 用默认 32；显存不足时减小批次", Tip: "每次推理的片段数上限；应用最多同时读取 32 段，显存不足时有界减小批次。0 使用官方默认。"),
        ["qwen_max_tokens"] = new("最大生成 token", Hint: "0 用默认 512；截断后细分失败片段", Tip: "每段识别的输出上限；0 使用官方默认 512。截断后自动细分失败段；仍失败才需适当调高，不会自动改写此值。"),
        ["qwen_model_directory"] = new("模型目录", Placeholder: "留空使用已校验模型", Pick: "选择目录", ReadOnly: true),
        ["aligner_model_directory"] = new("对齐模型目录", Placeholder: "留空使用已校验模型", Pick: "选择目录", ReadOnly: true),
    };

    public static Text? Find(string key) => Map.TryGetValue(key, out var text) ? text : null;
}
