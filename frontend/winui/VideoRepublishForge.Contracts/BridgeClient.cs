using System.Collections.Concurrent;
using System.Text.Json;

namespace VideoRepublishForge.Contracts;

/// <summary>One host session. A lost connection or uncertain request disables all further commands.</summary>
public sealed class BridgeClient : IAsyncDisposable
{
    private readonly Stream _input;
    private readonly Stream _output;
    private readonly string _sessionId;
    private readonly CancellationTokenSource _lifetime = new();
    private readonly SemaphoreSlim _writer = new(1, 1);
    private readonly SemaphoreSlim _requestSlots = new(128, 128);
    private sealed record PendingRequest(TaskCompletionSource<JsonElement> Completion, string? OperationId);
    private readonly ConcurrentDictionary<string, PendingRequest> _pending = new();
    private readonly TaskCompletionSource<JsonElement> _hello = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly Dictionary<string, long> _sequences = new();
    private Task? _readerTask;
    private int _disconnected;
    private bool _ready;
    private bool _hostSynthetic = true;
    private readonly HashSet<string> _capabilities = new(StringComparer.Ordinal);

    /// <summary>What this front end can call. The host intersects it with its own table.</summary>
    public static readonly string[] ClientCapabilities =
    {
        "app.bootstrap", "app.activate", "app.request_close", "app.close_action",
        "settings.get", "settings.update", "api.get", "api.update",
        "documents.synthetic", "documents.rows", "documents.edit", "documents.list", "documents.undo", "documents.redo",
        "documents.import_files", "documents.close", "documents.activate", "documents.export",
        "translation.simulate", "translation.start", "translation.stop",
        "tasks.get", "tasks.cancel", "decisions.respond",
        "window.get_state", "window.save_state", "diagnostics.ui_stall", "diagnostics.state",
        "documents.import_folder", "documents.merge_rows", "documents.delete_rows", "documents.records",
        "documents.restore_record", "documents.discard_records", "documents.clear_finished", "documents.resolve_source",
        "documents.link_video", "documents.relink_video", "documents.refresh_derived",
        "translation.append", "translation.prioritize", "translation.pause", "translation.retry_checkpoint",
        "subtitles.check_state", "subtitles.check", "subtitles.check_stop", "subtitles.suggest", "subtitles.add_term",
        "subtitles.dictionaries",
        "speech.state", "speech.add_files", "speech.add_alignment", "speech.remove", "speech.clear",
        "speech.get_params", "speech.update_params", "speech.preflight", "speech.start", "speech.stop",
        "speech.import_subtitle", "speech.reset_advanced", "speech.retry_timing", "speech.direct_output",
        "speech.preview_source", "speech.log", "speech.clear_log", "speech.monitor_start", "speech.monitor_stop",
        "online.state", "online.task_page", "online.parse", "online.cancel_parse", "online.result", "online.remove_result",
        "online.enqueue", "online.pause", "online.resume", "online.suspend", "online.cancel", "online.retry",
        "online.remove", "online.pause_all", "online.resume_all", "online.remove_finished",
        "online.import_subtitle", "online.queue_media", "online.set_options", "online.set_auth",
        "online.refresh_cookies", "online.import_cookie_file", "online.clear_partials",
        "online.estimate", "online.task_details", "online.reparse", "online.partials", "online.thumbnail",
        "app.busy", "api.tools_state", "api.check", "api.fetch_models",
        "submission.state", "submission.options", "submission.entry", "submission.add_videos", "submission.remove",
        "submission.update", "submission.update_source", "submission.reapply", "submission.refresh_media",
        "submission.apply_tag_group", "submission.recommend", "submission.adopt", "submission.dismiss_suggestion",
        "submission.validate", "submission.submit", "submission.resubmit", "submission.task_to_entry",
        "submission.cancel",
        "submission.remove_task", "submission.clear_finished", "submission.save_draft", "submission.load_draft",
        "submission.delete_draft", "submission.test_login", "submission.import_browser",
        "submission.import_cookie_file", "submission.logout", "submission.qr_start", "submission.qr_cancel",
        "submission.refresh_categories", "submission.set_defaults", "submission.set_templates",
        "terms.state", "terms.list", "terms.upsert", "terms.delete", "terms.set_enabled", "terms.move",
        "terms.import_file", "terms.export_file", "terms.preset_activate", "terms.preset_create",
        "terms.preset_copy", "terms.preset_rename", "terms.preset_delete",
        "components.state", "components.resolve", "components.check", "components.install", "components.cancel",
        "components.retry_official", "components.approve_fallback", "components.import_local",
        "submission.set_recommendation_options", "submission.preview_templates",
        "terms.stage_rows", "terms.replace_table", "terms.import_preview", "terms.import_rows",
        "components.check_all", "components.set_auto_check", "components.set_override", "components.versions",
        "components.details", "components.links", "components.opencode",
    };

    public BridgeClient(Stream input, Stream output, string sessionId)
    {
        _input = input;
        _output = output;
        _sessionId = sessionId;
        // Validate the launch identity before accessing either pipe.
        BridgeProtocol.Encode(BridgeProtocol.Message("hello", sessionId, new { }));
    }

    /// <summary>True when the host serves in-memory synthetic data (main.py --frontend winui --synthetic).</summary>
    public bool HostSynthetic => _hostSynthetic;

    /// <summary>Methods the host offered in its hello. Pages hide features the host does not provide.</summary>
    public bool Supports(string method) => _capabilities.Contains(method);

    public bool IsConnected => _ready && Volatile.Read(ref _disconnected) == 0;
    public event Action<string>? Disconnected;
    public event Action<JsonElement>? EventReceived;

    public async Task ConnectAsync(CancellationToken cancellationToken = default)
    {
        if (_readerTask is not null) throw new InvalidOperationException("The client has already started.");
        _readerTask = Task.Run(ReadLoopAsync);
        try
        {
            var hello = await _hello.Task.WaitAsync(TimeSpan.FromSeconds(10), cancellationToken);
            var helloPayload = hello.GetProperty("payload");
            if (BridgeProtocol.Integer(helloPayload, "max_frame_bytes") < BridgeProtocol.MaxFrameBytes)
                throw new BridgeProtocolException("unsupported_limit", "The host does not support the required frame limit.");
            _hostSynthetic = helloPayload.Bool("synthetic", true);
            var offered = helloPayload.GetProperty("capabilities");
            if (offered.ValueKind != JsonValueKind.Array || offered.GetArrayLength() > 512)
                throw new BridgeProtocolException("invalid_message", "Invalid host capability list.");
            foreach (var method in offered.EnumerateArray())
            {
                if (method.ValueKind != JsonValueKind.String || !BridgeProtocol.IsMethodName(method.GetString()!))
                    throw new BridgeProtocolException("invalid_message", "Invalid host capability name.");
                _capabilities.Add(method.GetString()!);
            }
            await WriteAsync(BridgeProtocol.Message("hello", _sessionId, new
            {
                app_version = "0.1.0", application = "VideoRepublishForge.Frontend", synthetic = _hostSynthetic,
                capabilities = ClientCapabilities,
                max_frame_bytes = BridgeProtocol.MaxFrameBytes,
                default_page_rows = 200,
            }), cancellationToken);
            if (Volatile.Read(ref _disconnected) != 0) throw new IOException("The host disconnected during startup.");
            _ready = true;
        }
        catch
        {
            Disconnect("连接初始化失败，请从同一入口重新启动。");
            throw;
        }
    }

    public async Task<JsonElement> RequestAsync(string method, object payload, bool mutation = false,
        TimeSpan? timeout = null, CancellationToken cancellationToken = default)
    {
        if (!IsConnected) throw new IOException("连接不可用，请重新启动。当前输入仍保留在界面中。");
        if (!_capabilities.Contains(method)) throw new BridgeProtocolException("unsupported_method", "后台服务没有提供此操作。");
        if (!_requestSlots.Wait(0)) throw new BridgeProtocolException("request_limit", "待确认操作过多，请等待已有操作返回。");
        var requestId = Guid.NewGuid().ToString("N");
        var operationId = mutation ? Guid.NewGuid().ToString("N") : null;
        var completion = new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously);
        if (!_pending.TryAdd(requestId, new PendingRequest(completion, operationId))) throw new InvalidOperationException("Duplicate request identity.");
        try
        {
            var message = BridgeProtocol.Message("request", _sessionId, payload, requestId, method,
                operationId);
            await WriteAsync(message, cancellationToken);
            var response = await completion.Task.WaitAsync(timeout ?? TimeSpan.FromSeconds(15), cancellationToken);
            if (response.TryGetProperty("error", out var error) && error.ValueKind != JsonValueKind.Null)
            {
                var code = error.TryGetProperty("code", out var c) ? c.GetString() ?? "host_error" : "host_error";
                var explanation = error.TryGetProperty("message", out var m) ? m.GetString() ?? "后台服务拒绝了操作。" : "后台服务拒绝了操作。";
                var actions = error.TryGetProperty("actions", out var a) && a.ValueKind == JsonValueKind.Array
                    ? a.EnumerateArray().Where(item => item.ValueKind == JsonValueKind.String).Select(item => item.GetString()!).ToList()
                    : new List<string>();
                throw new BridgeProtocolException(code, explanation, actions);
            }
            return response.GetProperty("payload").Clone();
        }
        catch (Exception ex) when (ex is TimeoutException or OperationCanceledException)
        {
            Disconnect("操作结果尚未确认，已停用后续操作。请保留输入并重新启动核对结果。");
            throw;
        }
        finally { _pending.TryRemove(requestId, out _); _requestSlots.Release(); }
    }

    private async Task WriteAsync(JsonElement message, CancellationToken cancellationToken)
    {
        var frame = BridgeProtocol.Encode(message);
        using var linked = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, _lifetime.Token);
        linked.CancelAfter(TimeSpan.FromSeconds(15));
        await _writer.WaitAsync(linked.Token);
        try
        {
            await _output.WriteAsync(frame, linked.Token);
            await _output.FlushAsync(linked.Token);
        }
        catch (Exception ex) when (ex is IOException or ObjectDisposedException)
        {
            Disconnect("无法向后台服务发送操作，请重新启动。");
            throw;
        }
        finally { _writer.Release(); }
    }

    private async Task ReadLoopAsync()
    {
        var decoder = new JsonlFrameDecoder();
        var bytes = new byte[8192];
        try
        {
            while (!_lifetime.IsCancellationRequested)
            {
                var count = await _input.ReadAsync(bytes, _lifetime.Token);
                if (count == 0)
                {
                    decoder.Finish();
                    Disconnect("与后台服务的连接已关闭。当前未提交的输入仍保留。");
                    return;
                }
                foreach (var message in decoder.Feed(bytes.AsSpan(0, count)))
                {
                    if (BridgeProtocol.RequiredString(message, "session_id") != _sessionId)
                        throw new BridgeProtocolException("session_mismatch", "The host session does not match.");
                    if (BridgeProtocol.Integer(message, "protocol_major") != BridgeProtocol.Major)
                        throw new BridgeProtocolException("version_mismatch", "Unsupported host protocol version.");
                    var type = BridgeProtocol.RequiredString(message, "type");
                    if (!_hello.Task.IsCompleted)
                    {
                        if (type != "hello") throw new BridgeProtocolException("handshake_required", "Expected host hello.");
                        _hello.TrySetResult(message);
                        continue;
                    }
                    if (BridgeProtocol.Integer(message, "protocol_minor") > BridgeProtocol.Minor)
                        throw new BridgeProtocolException("version_mismatch", "The host exceeded the negotiated minor version.");
                    if (type == "response")
                    {
                        var requestId = BridgeProtocol.RequiredString(message, "request_id");
                        if (!_pending.TryGetValue(requestId, out var pending))
                            throw new BridgeProtocolException("unknown_response", "Received an uncorrelated response.");
                        var actualOperation = message.TryGetProperty("operation_id", out var operation) ? operation.GetString() : null;
                        if (actualOperation != pending.OperationId)
                            throw new BridgeProtocolException("operation_mismatch", "Response operation identity does not match.");
                        if (!pending.Completion.TrySetResult(message))
                            throw new BridgeProtocolException("duplicate_response", "Received a duplicate response.");
                    }
                    else if (type == "event")
                    {
                        var stream = BridgeProtocol.RequiredString(message, "stream_id");
                        var sequence = BridgeProtocol.Integer(message, "sequence");
                        _sequences.TryGetValue(stream, out var previous);
                        if (previous == 0 && _sequences.Count >= 4096)
                            throw new BridgeProtocolException("stream_limit", "The host exceeded the event stream limit.");
                        if (sequence <= previous) continue;
                        if (sequence != previous + 1)
                            throw new BridgeProtocolException("event_gap", "The host event stream requires a new snapshot.");
                        _sequences[stream] = sequence;
                        EventReceived?.Invoke(message);
                    }
                    else throw new BridgeProtocolException("unexpected_message", "Unexpected host message.");
                }
            }
        }
        catch (OperationCanceledException) when (_lifetime.IsCancellationRequested) { }
        catch (Exception ex)
        {
            // Never write diagnostics to stdout: stdout is the protocol pipe.
            await Console.Error.WriteLineAsync($"Bridge disconnected ({ex.GetType().Name}).");
            Disconnect("与后台服务的连接发生错误，已停用操作。请重新启动并查看诊断记录。");
        }
    }

    private void Disconnect(string reason)
    {
        if (Interlocked.Exchange(ref _disconnected, 1) != 0) return;
        _ready = false;
        _lifetime.Cancel();
        _hello.TrySetException(new IOException(reason));
        foreach (var pending in _pending.Values) pending.Completion.TrySetException(new IOException(reason));
        Disconnected?.Invoke(reason);
    }

    public ValueTask DisposeAsync()
    {
        Disconnect("连接已结束。");
        // Standard-input cancellation is platform dependent; do not block the window on its reader.
        return ValueTask.CompletedTask;
    }
}
