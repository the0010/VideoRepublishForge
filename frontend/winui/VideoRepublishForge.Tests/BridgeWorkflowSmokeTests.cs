using System.Text.Json;
using System.Threading.Channels;
using VideoRepublishForge.Contracts;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>
/// Client contract smoke tests against a scripted, fragmented in-memory host. These do not run a
/// WinUI window, the Python host, an external API, or a real submission.
/// </summary>
public sealed class BridgeWorkflowSmokeTests
{
    private const string Session = "workflow-smoke";
    private static readonly string[] Capabilities =
    {
        "app.bootstrap", "api.get", "api.update", "api.check", "api.fetch_models",
        "documents.import_files", "documents.rows", "translation.start", "decisions.respond", "submission.submit",
    };

    private sealed class FragmentedInput : Stream
    {
        private readonly Channel<byte[]> _frames = Channel.CreateUnbounded<byte[]>();
        private byte[]? _frame;
        private int _offset;
        public void Send(JsonElement message) => _frames.Writer.TryWrite(BridgeProtocol.Encode(message));
        public void CloseHost() => _frames.Writer.TryComplete();
        public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
        {
            if (_frame is null || _offset == _frame.Length)
            {
                if (!await _frames.Reader.WaitToReadAsync(cancellationToken)) return 0;
                _frame = await _frames.Reader.ReadAsync(cancellationToken);
                _offset = 0;
            }
            var length = Math.Min(7, Math.Min(buffer.Length, _frame.Length - _offset));
            _frame.AsMemory(_offset, length).CopyTo(buffer);
            _offset += length;
            return length;
        }
        public override bool CanRead => true;
        public override bool CanSeek => false;
        public override bool CanWrite => false;
        public override long Length => throw new NotSupportedException();
        public override long Position { get => throw new NotSupportedException(); set => throw new NotSupportedException(); }
        public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        public override void Flush() { }
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }

    private sealed class HostOutput(Action<JsonElement> receive) : Stream
    {
        private readonly JsonlFrameDecoder _decoder = new();
        public override ValueTask WriteAsync(ReadOnlyMemory<byte> bytes, CancellationToken cancellationToken = default)
        {
            foreach (var message in _decoder.Feed(bytes.Span)) receive(message);
            return ValueTask.CompletedTask;
        }
        public override bool CanRead => false;
        public override bool CanSeek => false;
        public override bool CanWrite => true;
        public override long Length => throw new NotSupportedException();
        public override long Position { get => throw new NotSupportedException(); set => throw new NotSupportedException(); }
        public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        public override void Flush() { }
        public override Task FlushAsync(CancellationToken cancellationToken) => Task.CompletedTask;
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }

    private static void Hello(FragmentedInput input) => input.Send(BridgeProtocol.Message("hello", Session,
        new { app_version = "test", synthetic = false, capabilities = Capabilities,
            max_frame_bytes = BridgeProtocol.MaxFrameBytes, default_page_rows = 200 }));

    private static void Reply(FragmentedInput input, JsonElement request, object payload)
    {
        var message = Envelope(request);
        message["ok"] = true;
        message["payload"] = payload;
        input.Send(JsonSerializer.SerializeToElement(message));
    }

    private static void Fail(FragmentedInput input, JsonElement request, string code)
    {
        var message = Envelope(request);
        message["ok"] = false;
        message["error"] = new { code, message = "The host rejected this operation.", actions = Array.Empty<string>() };
        input.Send(JsonSerializer.SerializeToElement(message));
    }

    private static Dictionary<string, object?> Envelope(JsonElement request)
    {
        var message = new Dictionary<string, object?>
        {
            ["type"] = "response", ["protocol_major"] = 1, ["protocol_minor"] = 0,
            ["session_id"] = Session, ["request_id"] = request.GetProperty("request_id").GetString(),
        };
        if (request.TryGetProperty("operation_id", out var operation)) message["operation_id"] = operation.GetString();
        return message;
    }

    private static void Event(FragmentedInput input, string name, string stream, int sequence, object payload,
        string? taskId = null, string? runId = null, string? documentId = null)
    {
        var message = new Dictionary<string, object?>
        {
            ["type"] = "event", ["protocol_major"] = 1, ["protocol_minor"] = 0, ["session_id"] = Session,
            ["event"] = name, ["stream_id"] = stream, ["sequence"] = sequence, ["payload"] = payload,
        };
        if (taskId is not null) message["task_id"] = taskId;
        if (runId is not null) message["run_id"] = runId;
        if (documentId is not null) message["document_id"] = documentId;
        input.Send(JsonSerializer.SerializeToElement(message));
    }

    [Fact]
    public async Task ApiTranslationAndOneUseSubmissionFlowCorrelatesRequestsAndEvents()
    {
        var input = new FragmentedInput();
        var sent = new List<JsonElement>();
        var events = Channel.CreateUnbounded<JsonElement>();
        var decisionAnswered = false;
        var decisionConsumed = false;
        var output = new HostOutput(message =>
        {
            sent.Add(message);
            if (message.GetProperty("type").GetString() != "request") return;
            var method = message.GetProperty("method").GetString();
            var payload = message.GetProperty("payload");
            switch (method)
            {
                case "app.bootstrap": Reply(input, message, new { }); break;
                case "api.get": Reply(input, message, new { revision = 1, config = new { model = "initial" }, secrets = new { api_key = new { configured = true } } }); break;
                case "api.update":
                    Assert.Equal(1, payload.GetProperty("expected_revision").GetInt32());
                    Assert.Equal("model-a", payload.GetProperty("changes").GetProperty("model").GetString());
                    Reply(input, message, new { revision = 2, config = new { model = "model-a" }, secrets = new { api_key = new { configured = true } } });
                    break;
                case "api.check":
                    Reply(input, message, new { checking = true });
                    Event(input, "api.tools_changed", "api-tools", 1, new { checking = false, results = new[] { new { label = "main", ok = true } } });
                    break;
                case "api.fetch_models":
                    Assert.Equal("main", payload.GetProperty("side").GetString());
                    Reply(input, message, new { fetching = "main" });
                    Event(input, "api.tools_changed", "api-tools", 2, new { fetching = "", models = new { main = new[] { "model-a", "model-b" } } });
                    break;
                case "documents.import_files":
                    Assert.Equal(@"C:\smoke\sample.srt", payload.GetProperty("paths")[0].GetString());
                    Reply(input, message, new { imported = new[] { new { document_id = "doc-1" } }, active_document_id = "doc-1" });
                    break;
                case "translation.start":
                    Assert.Equal("doc-1", payload.GetProperty("document_id").GetString());
                    Reply(input, message, new { status = "started", task = new { task_id = "task-1", run_id = "run-1", state = "running" } });
                    Event(input, "tasks.changed", "task-1", 1, new { state = "running", completed = 0, total = 1 }, "task-1", "run-1");
                    Event(input, "documents.rows_changed", "doc-1", 1, new { all = false, row_ids = new[] { "row-1" } }, documentId: "doc-1");
                    Event(input, "tasks.changed", "task-1", 2, new { state = "completed", terminal = true, completed = 1, total = 1 }, "task-1", "run-1");
                    break;
                case "documents.rows":
                    Assert.Equal("doc-1", payload.GetProperty("document_id").GetString());
                    Reply(input, message, new { rows = new[] { new { row_id = "row-1", source = "Hello", translation = "Bonjour" } }, next_offset = 1, total = 1 });
                    break;
                case "submission.submit":
                    Assert.Equal("entry-1", payload.GetProperty("entry_id").GetString());
                    if (!payload.TryGetProperty("decision_id", out var id))
                        Reply(input, message, new { status = "needs_decision", kind = "submit", decision = new { decision_id = "decision-1", scope = "submission:submit:abc", options = new[] { "proceed", "cancel" }, expires_in_ms = 300000 } });
                    else if (!decisionAnswered || decisionConsumed || id.GetString() != "decision-1") Fail(input, message, "decision_required");
                    else { decisionConsumed = true; Reply(input, message, new { status = "queued", task_id = "upload-1", state = new { } }); }
                    break;
                case "decisions.respond":
                    Assert.Equal("decision-1", payload.GetProperty("decision_id").GetString());
                    Assert.Equal("submission:submit:abc", payload.GetProperty("scope").GetString());
                    Assert.Equal("proceed", payload.GetProperty("option").GetString());
                    decisionAnswered = true;
                    Reply(input, message, new { decision_id = "decision-1", scope = "submission:submit:abc", option = "proceed", accepted = true });
                    break;
                default: throw new InvalidOperationException($"Unexpected method: {method}");
            }
        });
        Hello(input);
        await using var client = new BridgeClient(input, output, Session);
        client.EventReceived += message => events.Writer.TryWrite(message.Clone());
        await client.ConnectAsync();
        Assert.False(client.HostSynthetic);
        Assert.All(Capabilities, capability => Assert.True(client.Supports(capability)));
        Assert.False(client.Supports("submission.resubmit"));
        var hello = Assert.Single(sent);
        Assert.Equal("hello", hello.GetProperty("type").GetString());
        Assert.Contains(hello.GetProperty("payload").GetProperty("capabilities").EnumerateArray(), item => item.GetString() == "api.fetch_models");

        await client.RequestAsync("app.bootstrap", new { });
        var api = await client.RequestAsync("api.get", new { });
        var updated = await client.RequestAsync("api.update", new { expected_revision = api.GetProperty("revision").GetInt32(), changes = new { model = "model-a" }, secrets = new { api_key = "test-secret" }, clear_secrets = Array.Empty<string>() }, mutation: true);
        Assert.Equal(2, updated.GetProperty("revision").GetInt32());
        Assert.DoesNotContain("test-secret", updated.GetRawText());
        Assert.True((await client.RequestAsync("api.check", new { }, mutation: true)).GetProperty("checking").GetBoolean());
        var checkEvent = await events.Reader.ReadAsync().AsTask().WaitAsync(TimeSpan.FromSeconds(5));
        Assert.True(checkEvent.GetProperty("payload").GetProperty("results")[0].GetProperty("ok").GetBoolean());
        Assert.Equal("main", (await client.RequestAsync("api.fetch_models", new { side = "main" }, mutation: true)).GetProperty("fetching").GetString());
        var modelsEvent = await events.Reader.ReadAsync().AsTask().WaitAsync(TimeSpan.FromSeconds(5));
        Assert.Equal("model-b", modelsEvent.GetProperty("payload").GetProperty("models").GetProperty("main")[1].GetString());
        var imported = await client.RequestAsync("documents.import_files", new { paths = new[] { @"C:\smoke\sample.srt" } }, mutation: true);
        var documentId = imported.GetProperty("active_document_id").GetString();
        var started = await client.RequestAsync("translation.start", new { scope = "current", mode = "continue", document_id = documentId }, mutation: true);
        Assert.Equal("task-1", started.GetProperty("task").GetProperty("task_id").GetString());
        var taskStarted = await events.Reader.ReadAsync().AsTask().WaitAsync(TimeSpan.FromSeconds(5));
        var rowsChanged = await events.Reader.ReadAsync().AsTask().WaitAsync(TimeSpan.FromSeconds(5));
        var taskFinished = await events.Reader.ReadAsync().AsTask().WaitAsync(TimeSpan.FromSeconds(5));
        Assert.Equal("tasks.changed", taskStarted.GetProperty("event").GetString());
        Assert.Equal("run-1", taskStarted.GetProperty("run_id").GetString());
        Assert.Equal("documents.rows_changed", rowsChanged.GetProperty("event").GetString());
        Assert.Equal("doc-1", rowsChanged.GetProperty("document_id").GetString());
        Assert.Equal("completed", taskFinished.GetProperty("payload").GetProperty("state").GetString());
        Assert.Equal(2, taskFinished.GetProperty("sequence").GetInt32());
        var rows = await client.RequestAsync("documents.rows", new { document_id = documentId, offset = 0, limit = 200 });
        Assert.Equal("Bonjour", rows.GetProperty("rows")[0].GetProperty("translation").GetString());

        var question = await client.RequestAsync("submission.submit", new { entry_id = "entry-1" }, mutation: true);
        Assert.Equal("needs_decision", question.GetProperty("status").GetString());
        var decision = question.GetProperty("decision");
        var decisionId = decision.GetProperty("decision_id").GetString();
        var scope = decision.GetProperty("scope").GetString();
        Assert.Contains(decision.GetProperty("options").EnumerateArray(), option => option.GetString() == "proceed");
        var accepted = await client.RequestAsync("decisions.respond", new { decision_id = decisionId, scope, option = "proceed" }, mutation: true);
        Assert.True(accepted.GetProperty("accepted").GetBoolean());
        var queued = await client.RequestAsync("submission.submit", new { entry_id = "entry-1", decision_id = decisionId }, mutation: true);
        Assert.Equal("upload-1", queued.GetProperty("task_id").GetString());
        var replay = await Assert.ThrowsAsync<BridgeProtocolException>(() => client.RequestAsync("submission.submit", new { entry_id = "entry-1", decision_id = decisionId }, mutation: true));
        Assert.Equal("decision_required", replay.Code);
        Assert.True(client.IsConnected);

        var requests = sent.Where(m => m.GetProperty("type").GetString() == "request").ToArray();
        Assert.Equal(12, requests.Length);
        Assert.Equal(requests.Length, requests.Select(m => m.GetProperty("request_id").GetString()).Distinct().Count());
        var operations = requests.Where(m => m.TryGetProperty("operation_id", out _)).Select(m => m.GetProperty("operation_id").GetString()).ToArray();
        Assert.Equal(9, operations.Length);
        Assert.Equal(operations.Length, operations.Distinct().Count());
        Assert.DoesNotContain(requests.Where(m => m.GetProperty("method").GetString() is "app.bootstrap" or "api.get" or "documents.rows"), m => m.TryGetProperty("operation_id", out _));
    }

    [Fact]
    public async Task SubmissionDomainFailureKeepsConnectionAndDoesNotRetry()
    {
        var input = new FragmentedInput();
        var requests = new List<JsonElement>();
        var output = new HostOutput(message =>
        {
            if (message.GetProperty("type").GetString() != "request") return;
            requests.Add(message);
            Fail(input, message, "duplicate_task");
        });
        Hello(input);
        await using var client = new BridgeClient(input, output, Session);
        await client.ConnectAsync();
        var failure = await Assert.ThrowsAsync<BridgeProtocolException>(() => client.RequestAsync("submission.submit", new { entry_id = "entry-1", decision_id = "decision-1" }, mutation: true));
        Assert.Equal("duplicate_task", failure.Code);
        Assert.True(client.IsConnected);
        Assert.Single(requests);
        Assert.True(requests[0].TryGetProperty("operation_id", out _));
    }

    [Fact]
    public async Task LostSubmissionResponseIsUnknownAndNeverAutomaticallyResent()
    {
        var input = new FragmentedInput();
        var requests = new List<JsonElement>();
        var output = new HostOutput(message =>
        {
            if (message.GetProperty("type").GetString() != "request") return;
            requests.Add(message);
            input.CloseHost(); // The host may have accepted the operation before the response was lost.
        });
        Hello(input);
        await using var client = new BridgeClient(input, output, Session);
        await client.ConnectAsync();
        await Assert.ThrowsAsync<IOException>(() => client.RequestAsync("submission.submit", new { entry_id = "entry-1", decision_id = "decision-1" }, mutation: true));
        Assert.False(client.IsConnected);
        await Assert.ThrowsAsync<IOException>(() => client.RequestAsync("submission.submit", new { entry_id = "entry-1", decision_id = "decision-1" }, mutation: true));
        Assert.Single(requests);
        Assert.True(requests[0].TryGetProperty("operation_id", out _));
    }
}
