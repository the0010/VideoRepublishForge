using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>
/// The "模型与接口" route: the main API, the connection check and the backup API. Which rows apply depends on the provider's kind (a local CLI has no address or
/// key, only a compatible endpoint takes json_schema and a reasoning effort, ...); the model is ONE editable box fed by the custom list and the fetched models.
/// Checking and fetching use the SAVED configuration (the key never travels with a check), so with unsaved API edits the buttons say "保存并…" and save first.
/// </summary>
public sealed partial class ProductSettingsPage
{
    private static readonly string[] CodexFallbackEfforts = { "low", "medium", "high", "xhigh", "max", "ultra" };
    private static readonly string[] GenericEfforts = { "minimal", "low", "medium", "high", "xhigh", "max" };
    private const string CodexProvider = ProviderRules.CodexProvider;

    private ChoiceField _provider = null!;
    private ChoiceField _backupProvider = null!;
    private TextField _baseUrl = null!;
    private TextField _backupBaseUrl = null!;
    private ModelPickerField _model = null!;
    private ModelPickerField _backupModel = null!;
    private CustomModelsField _customModels = null!;
    private ChoiceField _effort = null!;
    private ToggleField _backupEnabled = null!;
    private ToggleField _tryReasoning = null!;
    private Dictionary<string, (string BaseUrl, string Model)> _providerDefaults = new();
    private Dictionary<string, string> _providerKinds = new();
    private JsonElement _efforts;
    private IReadOnlyList<string> _fetchedMain = Array.Empty<string>();
    private IReadOnlyList<string> _fetchedBackup = Array.Empty<string>();
    private readonly TextBlock _checkStatus = new() { Text = "尚未检查", VerticalAlignment = VerticalAlignment.Center, MinWidth = 120, MaxWidth = 320, TextTrimming = TextTrimming.CharacterEllipsis, Style = (Style)Application.Current.Resources["VrfMutedTextStyle"] };
    private readonly Button _checkButton = new() { Content = "立即检查" };
    private readonly List<FrameworkElement> _backupRows = new();
    private FrameworkElement _rowBaseUrl = null!, _rowKey = null!, _rowEndpoint = null!, _rowTemperature = null!, _rowSchema = null!, _rowReasoning = null!,
        _rowEffort = null!, _rowCodexPath = null!, _rowOpenCodePath = null!, _rowBackupBaseUrl = null!, _rowBackupKey = null!, _rowBackupEndpoint = null!;
    private bool _apiRulesBuilt;

    private static string KindOf(JsonElement provider) => ProviderRules.KindOf(provider.Str("name"), provider.Str("kind"), provider.Bool("local_cli"));

    private string KindFor(string provider) =>
        _providerKinds.TryGetValue(provider, out var kind) ? kind : ProviderRules.KindOf(provider, null, provider == CodexProvider);

    private object? ValueOf(SettingField field) { field.TryCollect(out var value); return value; }

    private void CreateApiFields()
    {
        _customModels = Api(new CustomModelsField("custom_models", "自定义模型列表"));
        _provider = Api(new ChoiceField("provider", "服务商", Array.Empty<(string, string)>()) { Icon = "Cloud" });
        _baseUrl = Api(new TextField("base_url", "接口地址", "https://api.openai.com/v1", "直接使用端点时，填写完整请求地址") { Icon = "Globe" });
        Api(new ChoiceField("request_endpoint", "请求端点", Endpoints, help: "已有 /v1 时不会重复补充") { Icon = "Link" });
        _model = Api(new ModelPickerField("model", "翻译使用的模型", _customModels, () => FetchModelsAsync("main")) { Icon = "Diagnostic" });
        Api(new DoubleField("temperature", "采样温度", 0, 2, 0.1, "字幕翻译建议 0.0–0.5") { Icon = "Play" });
        Api(new IntField("timeout", "单次请求超时", 5, 3600, "超时视为失败；慢模型可适当延长", "秒") { Icon = "Monitor" });
        Api(new ToggleField("try_schema_in_compatible", "严格匹配字幕格式", "接口不支持时回退普通 JSON", "尝试使用") { Icon = "Code" });
        _tryReasoning = Api(new ToggleField("try_reasoning_effort", "模型思考强度", "部分模型支持；高强度增加耗时或用量", "尝试使用") { Icon = "Repair" });
        _effort = Api(new ChoiceField("reasoning_effort", "推理强度", GenericEfforts.Select(item => (item, item))));
        Api(new TextField("codex_cli_path", "Codex CLI 路径", "留空时查找 PATH 或 Codex 默认安装目录中的 codex.exe", "使用 Codex / CC Switch 当前提供商、接口和认证；下次请求生效。模型留空跟随配置，填写则覆盖。") { Icon = "Repair" });
        Api(new TextField("opencode_cli_path", "OpenCode CLI 路径", "留空时优先使用项目本机组件，再查找 PATH", "使用官方 v2 CLI；免费状态可能变化") { Icon = "Repair" });
        Api(new ToggleField("auto_check_connection", "自动检查", null, "自动检查"));

        _backupEnabled = Api(new ToggleField("backup_enabled", "主 API 不可用时自动切换", "重试失败后切换；凭据或请求错误除外", "启用") { Icon = "Sync" });
        _backupProvider = Api(new ChoiceField("backup_provider", "备用服务商", Array.Empty<(string, string)>(), help: "默认跟随主服务商，可单独选择") { Icon = "Sync" });
        _backupBaseUrl = Api(new TextField("backup_base_url", "备用接口地址", "https://api.example.com/v1", "直接使用端点时，填写完整请求地址") { Icon = "Globe" });
        Api(new ChoiceField("backup_request_endpoint", "备用请求端点", Endpoints) { Icon = "Link" });
        _backupModel = Api(new ModelPickerField("backup_model", "备用模型", _customModels, () => FetchModelsAsync("backup")) { Icon = "Diagnostic", Help = "共用主接口的温度、超时与输出格式" });
        // Not a Qt card: the field stays loaded and unchanged (it is only sent when changed), but it has no place in the Qt-shaped layout.
        Api(new ChoiceField("backup_trigger", "切换条件", new[] { ("any_error", "任何错误"), ("transport_only", "仅传输类错误"), ("never", "从不切换") }));

        _provider.ValueChanged += provider => { OnProviderChanged(provider, _baseUrl, _model); ApplyApiRules(animate: true); UpdateEffortChoices(); };
        _backupProvider.ValueChanged += provider => { OnProviderChanged(provider, _backupBaseUrl, _backupModel); ApplyApiRules(animate: true); UpdateEffortChoices(); };
        _backupEnabled.Edited += () => { ApplyApiRules(animate: true); UpdateEffortChoices(); };
        _tryReasoning.Edited += () => ApplyApiRules(animate: false);
        _checkButton.Click += async (_, _) => await CheckApiAsync();
    }

    private FrameworkElement BuildApiRoute()
    {
        const string KeyHelp = "密钥以明文保存在本机";
        _rowBaseUrl = R("base_url");
        _rowEndpoint = R("request_endpoint");
        _rowKey = SettingLayout.Row(_apiKey.Label, KeyHelp, _apiKey.Editor, "Contact");
        _rowTemperature = R("temperature");
        _rowSchema = R("try_schema_in_compatible");
        _rowReasoning = SettingLayout.Row("模型思考强度", "部分模型支持；高强度增加耗时或用量", PageKit.Row(Lookup("try_reasoning_effort").Editor, _effort.Editor), "Repair");
        _rowEffort = _rowReasoning;
        _rowCodexPath = R("codex_cli_path");
        _rowOpenCodePath = R("opencode_cli_path");
        var checkCard = SettingLayout.Row("接口连接检查", "检查模型列表或 Codex 本机配置，不发送推理请求",
            PageKit.Row(_checkStatus, Lookup("auto_check_connection").Editor, _checkButton), "Cloud");
        var main = SettingLayout.Section("主 API", "", new[]
        {
            R("provider"), _rowBaseUrl, _rowEndpoint, _rowKey, R("model"), _rowCodexPath, _rowOpenCodePath, checkCard,
            _rowTemperature, R("timeout"), _rowSchema, _rowReasoning,
        });

        _rowBackupBaseUrl = R("backup_base_url");
        _rowBackupEndpoint = R("backup_request_endpoint");
        _rowBackupKey = SettingLayout.Row(_backupKey.Label, "无需密钥时可留空", _backupKey.Editor, "Contact");
        var backupRows = new FrameworkElement[]
        {
            R("backup_provider"), R("backup_enabled"), _rowBackupBaseUrl, _rowBackupEndpoint, _rowBackupKey, R("backup_model"),
        };
        _backupRows.Clear();
        _backupRows.AddRange(new[] { _rowBackupBaseUrl, _rowBackupEndpoint, _rowBackupKey, backupRows[5] });
        var backup = SettingLayout.Section("备用 API", "", backupRows);
        _apiRulesBuilt = true;
        ApplyApiRules(animate: false);
        return Page(main, backup);
    }

    /// <summary>Shows the rows the provider(s) need and enables the backup rows only while the backup is on.</summary>
    private void ApplyApiRules(bool animate)
    {
        if (!_apiRulesBuilt) return;
        var mainProvider = _provider.Value;
        var mainKind = KindFor(mainProvider);
        var backupProvider = _backupProvider.Value;
        var backupKind = KindFor(backupProvider.Length > 0 ? backupProvider : mainProvider);
        var backupOn = _backupEnabled.IsOn;
        var show = ProviderRules.Visibility(mainProvider, mainKind, backupOn, backupProvider, backupKind);
        animate &= IsLoaded;
        SettingLayout.SetShown(_rowBaseUrl, show.BaseUrl, animate);
        SettingLayout.SetShown(_rowKey, show.ApiKey, animate);
        SettingLayout.SetShown(_rowEndpoint, show.Endpoint, animate);
        SettingLayout.SetShown(_rowTemperature, show.Temperature, animate);
        SettingLayout.SetShown(_rowSchema, show.Schema, animate);
        SettingLayout.SetShown(_rowReasoning, show.Reasoning, animate);
        SettingLayout.SetShown(_rowEffort, show.Reasoning, animate);
        SettingLayout.SetShown(_rowCodexPath, show.CodexPath, animate);
        SettingLayout.SetShown(_rowOpenCodePath, show.OpenCodePath, animate);
        SettingLayout.SetShown(_rowBackupBaseUrl, show.BackupBaseUrl, animate);
        SettingLayout.SetShown(_rowBackupKey, show.BackupApiKey, animate);
        SettingLayout.SetShown(_rowBackupEndpoint, show.BackupEndpoint, animate);
        // Like Qt: the explanation under "模型思考强度" follows the provider (Codex has its own default and its own list of levels).
        var codexEffort = mainProvider == CodexProvider || (backupOn && (backupProvider.Length > 0 ? backupProvider : mainProvider) == CodexProvider);
        SettingLayout.SetHelp(_rowReasoning, codexEffort ? "官方目录模型默认 low；启用后按所选强度调用，自定义模型默认跟随本机配置。" : "仅部分模型支持；高强度可能增加耗时或用量。");
        _effort.SetEnabled(show.Reasoning && _tryReasoning.IsOn && App.Bridge?.IsConnected == true && !_busy);
        _model.SetFetchLabel(ProviderRules.FetchLabel(mainKind));
        _backupModel.SetFetchLabel(ProviderRules.FetchLabel(backupKind));
        // The backup cards stay in place but cannot be edited while the backup is off (the provider and the switch itself stay editable, as in Qt).
        foreach (var row in _backupRows) SettingLayout.SetEnabled(row, backupOn);
    }

    private void OnProviderChanged(string provider, TextField baseUrl, ModelPickerField model)
    {
        if (!_loaded || _loading || !_providerDefaults.TryGetValue(provider, out var defaults)) return;
        // Like the Qt form: choosing a provider proposes its default address and model. The host applies explicit values over its own
        // defaults, so these remain visible and editable.
        if (defaults.BaseUrl.Length > 0) baseUrl.SetText(defaults.BaseUrl);
        if (defaults.Model.Length > 0 || provider == CodexProvider) model.SetText(defaults.Model);
    }

    // ---- reasoning effort follows the Codex catalog -----------------------------------------------------------------------------------------

    private void UpdateEffortChoices()
    {
        var selections = new List<(string Side, string Model)>();
        if (_provider.Value == CodexProvider) selections.Add(("main", _model.Model));
        var backupOn = _backupEnabled.IsOn;
        var backupEffective = _backupProvider.Value.Length > 0 ? _backupProvider.Value : _provider.Value;
        if (backupOn && backupEffective == CodexProvider) selections.Add(("backup", _backupModel.Model));
        var lists = new List<List<string>>();
        var defaultEffort = string.Empty;
        foreach (var (side, model) in selections)
        {
            var info = _efforts.Obj(side).Obj(model);
            var supported = info.Strings("supported").ToList();
            if (supported.Count == 0) continue;
            lists.Add(supported);
            if (defaultEffort.Length == 0) defaultEffort = info.Str("default");
        }
        List<string> choices;
        if (lists.Count > 0)
        {
            choices = lists[0];
            foreach (var other in lists.Skip(1))
            {
                var common = choices.Where(other.Contains).ToList();
                if (common.Count > 0) choices = common;
            }
        }
        else choices = (selections.Count > 0 ? CodexFallbackEfforts : GenericEfforts).ToList();
        var current = _effort.Value;
        if (!choices.Contains(current))
            current = choices.Contains("low") ? "low" : choices.Contains(defaultEffort) ? defaultEffort : choices[0];
        _effort.ReplaceChoices(choices.Select(item => (item, item)));
        _effort.Value = current;
    }

    // ---- connection check and model lists ---------------------------------------------------------------------------------------------------

    private void OnHostEvent(JsonElement message)
    {
        if (message.GetProperty("event").GetString() != "api.tools_changed") return;
        var payload = message.GetProperty("payload").Clone();
        DispatcherQueue.TryEnqueue(() => ApplyTools(payload));
    }

    private async Task RefreshToolsAsync()
    {
        try { ApplyTools((await App.Bridge!.RequestAsync("api.tools_state", new { })).Clone()); } catch (Exception) { /* optional */ }
    }

    private void ApplyTools(JsonElement state)
    {
        _efforts = state.Obj("efforts").ValueKind == JsonValueKind.Object ? state.Obj("efforts").Clone() : default;
        var models = state.Obj("models");
        _fetchedMain = models.Strings("main");
        _fetchedBackup = models.Strings("backup");
        _model.SetFetched(_fetchedMain);
        _backupModel.SetFetched(_fetchedBackup);
        var fetching = state.Str("fetching");
        var mainBusy = fetching.Length > 0 && fetching != "backup";
        var backupBusy = fetching.Length > 0 && fetching != "main";
        _model.SetFetching(mainBusy);
        _backupModel.SetFetching(backupBusy);
        var errors = state.Obj("model_errors");
        if (mainBusy) _model.SetStatus("正在获取模型列表…");
        else if (errors.Str("main").Length > 0) _model.SetStatus($"获取模型失败：{errors.Str("main")}");
        if (backupBusy) _backupModel.SetStatus("正在获取模型列表…");
        else if (errors.Str("backup").Length > 0) _backupModel.SetStatus($"获取模型失败：{errors.Str("backup")}");

        if (state.Bool("checking")) SetCheckStatus("正在检查…");
        else
        {
            var lines = state.Items("results").Select(result => $"{result.Str("label")}：{result.Str("detail")}".TrimEnd('：')).ToList();
            SetCheckStatus(lines.Count == 0 ? "尚未检查" : string.Join("；", lines));
        }
        UpdateEffortChoices();
        UpdateCheckButtons();
    }

    private void SetCheckStatus(string text)
    {
        _checkStatus.Text = text;
        ToolTipService.SetToolTip(_checkStatus, text);
    }

    /// <summary>Nothing starts without a connection; a pending API change is written before the check starts (see <see cref="EnsureApiSavedAsync"/>).</summary>
    private void UpdateCheckButtons()
    {
        _checkButton.Content = "立即检查";
        _checkButton.IsEnabled = App.Bridge?.IsConnected == true && _loaded && !_busy;
        ToolTipService.SetToolTip(_checkButton, "先写入刚改动的 API 设置，再用已保存的配置检查连接（密钥不会随检查发送）。");
    }

    /// <summary>The host checks and lists models with the SAVED configuration; unsaved API edits are saved first. False when that save failed (the edits stay on the page).</summary>
    private async Task<bool> EnsureApiSavedAsync()
    {
        _saveTimer?.Stop();
        if (!ApiDirty()) return _savingTask is { IsCompleted: false } running ? await running : true;
        return await SaveAsync();
    }

    private async Task CheckApiAsync()
    {
        if (!await EnsureApiSavedAsync()) return;
        try
        {
            ApplyTools((await App.Bridge!.RequestAsync("api.check", new { }, mutation: true)).Clone());
        }
        catch (Exception ex) { PageKit.Notify("settings.error", $"无法检查：{HostUi.Describe(ex)}", InfoBarSeverity.Error); }
    }

    private async Task FetchModelsAsync(string side)
    {
        if (!await EnsureApiSavedAsync()) return;
        try
        {
            ApplyTools((await App.Bridge!.RequestAsync("api.fetch_models", new { side }, mutation: true)).Clone());
        }
        catch (Exception ex)
        {
            (side == "main" ? _model : _backupModel).SetStatus($"无法获取模型列表：{HostUi.Describe(ex)}");
        }
    }
}
