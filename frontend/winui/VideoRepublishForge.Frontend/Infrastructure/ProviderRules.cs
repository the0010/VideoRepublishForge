namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>Which API controls apply to the chosen provider(s); see <see cref="ProviderRules.Visibility"/>.</summary>
public sealed record ApiVisibility(
    bool BaseUrl, bool ApiKey, bool Endpoint, bool Temperature, bool Schema, bool Reasoning, bool CodexPath, bool OpenCodePath,
    bool BackupBaseUrl, bool BackupApiKey, bool BackupEndpoint);

/// <summary>
/// Which controls of the API settings a provider needs, as plain functions (no WinUI type; the tests project links this file). The host's provider list says
/// what each provider is (<c>kind</c>: <c>codex</c> / <c>opencode</c> = a local CLI without address and key, <c>compatible</c> = an OpenAI-style endpoint that may take
/// json_schema and a reasoning effort, <c>hosted</c> = a fixed service); an older host that sends no kind is answered from the names (the same rules as the Qt form).
/// </summary>
public static class ProviderRules
{
    public const string CompatibleProvider = "OpenAI-Compatible";
    public const string CodexProvider = "Codex (local-CC-Switch-compatible)";
    public const string OpenCodeProvider = "OpenCode (local)";

    public static bool IsLocal(string kind) => kind is "codex" or "opencode";

    /// <summary>The kind the host reports, or a derived one when it reports none.</summary>
    public static string KindOf(string name, string? hostKind, bool localCli)
    {
        if (hostKind is "codex" or "opencode" or "compatible" or "hosted") return hostKind;
        if (name is CodexProvider or "Codex (local)") return "codex";
        if (name == OpenCodeProvider) return "opencode";
        if (localCli) return "codex";
        return name is CompatibleProvider or "OpenCode Zen" or "NVIDIA NIM" ? "compatible" : "hosted";
    }

    /// <summary>
    /// The rows to show. An empty backup provider means "same as the main one". Backup rows follow the backup provider whether or not the backup is on (they are
    /// disabled, not hidden, while it is off); the shared rows (temperature, reasoning, CLI paths) also show when only the backup needs them.
    /// </summary>
    public static ApiVisibility Visibility(string mainProvider, string mainKind, bool backupEnabled, string backupProvider, string backupKind)
    {
        var effectiveBackupProvider = backupProvider.Length > 0 ? backupProvider : mainProvider;
        var mainLocal = IsLocal(mainKind);
        var backupLocal = IsLocal(backupKind);
        var backupCodex = backupEnabled && backupKind == "codex";
        return new ApiVisibility(
            BaseUrl: !mainLocal,
            ApiKey: !mainLocal,
            Endpoint: mainProvider == CompatibleProvider,
            Temperature: !mainLocal || (backupEnabled && !backupLocal),
            Schema: mainKind == "compatible",
            Reasoning: mainKind == "compatible" || mainKind == "codex" || backupCodex,
            CodexPath: mainKind == "codex" || backupCodex,
            OpenCodePath: mainKind == "opencode" || (backupEnabled && backupKind == "opencode"),
            BackupBaseUrl: !backupLocal,
            BackupApiKey: !backupLocal,
            BackupEndpoint: effectiveBackupProvider == CompatibleProvider);
    }

    /// <summary>The label of the button that lists a provider's models.</summary>
    public static string FetchLabel(string kind) => kind switch
    {
        "opencode" => "从 OpenCode 获取",
        "codex" => "从 Codex 获取",
        _ => "从服务器拉取",
    };
}
