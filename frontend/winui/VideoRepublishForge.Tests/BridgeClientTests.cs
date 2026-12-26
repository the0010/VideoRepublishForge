using System.Text.Json;
using System.Threading.Channels;
using VideoRepublishForge.Contracts;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class BridgeClientTests
{
    private const string SessionId = "client-test-session";

    // Controlled in-memory pipes exercise the real reader and request correlation without a window.
    private sealed class InputPipe : Stream
    {
        private readonly Channel<byte[]> _frames = Channel.CreateUnbounded<byte[]>();
        private byte[]? _current;
        private int _offset;
        public void Send(JsonElement message) => _frames.Writer.TryWrite(BridgeProtocol.Encode(message));
        public void CloseHost() => _frames.Writer.TryComplete();
        public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
        {
            if (_current is null || _offset == _current.Length)
            {
                if (!await _frames.Reader.WaitToReadAsync(cancellationToken)) return 0;
                _current = await _frames.Reader.ReadAsync(cancellationToken);
                _offset = 0;
            }
            var length = Math.Min(buffer.Length, _current.Length - _offset);
            _current.AsMemory(_offset, length).CopyTo(buffer);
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

    private sealed class OutputPipe(Action<JsonElement> onMessage) : Stream
    {
        public int RequestCount { get; private set; }
        public override ValueTask WriteAsync(ReadOnlyMemory<byte> bytes, CancellationToken cancellationToken = default)
        {
            var message = BridgeProtocol.Decode(bytes.Span);
            if (message.GetProperty("type").GetString() == "request") RequestCount++;
            onMessage(message);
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

    private static void Hello(InputPipe input, string session = SessionId, int frameLimit = BridgeProtocol.MaxFrameBytes, string capability = "documents.edit") => input.Send(BridgeProtocol.Message("hello", session,
        new { app_version = "test", capabilities = new[] { capability, "documents.rows" }, max_frame_bytes = frameLimit, default_page_rows = 200 }));

    private static JsonElement Response(JsonElement request, bool ok = true, string? operationOverride = null, string? requestOverride = null, int minor = 0)
    {
        var response = new Dictionary<string, object?>
        {
            ["type"] = "response", ["protocol_major"] = 1, ["protocol_minor"] = minor,
            ["session_id"] = SessionId, ["request_id"] = requestOverride ?? request.GetProperty("request_id").GetString(), ["ok"] = ok,
        };
        if (request.TryGetProperty("operation_id", out var operation)) response["operation_id"] = operationOverride ?? operation.GetString();
        if (ok) response["payload"] = new { revision = 3 };
        else response["error"] = new { code = "revision_conflict", message = "Keep the draft and refresh.", actions = new[] { "Refresh" } };
        return JsonSerializer.SerializeToElement(response);
    }

    [Fact]
    public async Task MutatingRequestCorrelatesResponseAndReturnsConfirmedPayload()
    {
        var input = new InputPipe();
        JsonElement sent = default;
        var output = new OutputPipe(message =>
        {
            if (message.GetProperty("type").GetString() != "request") return;
            sent = message;
            input.Send(Response(message));
        });
        Hello(input);
        await using var client = new BridgeClient(input, output, SessionId);
        await client.ConnectAsync();
        var result = await client.RequestAsync("documents.edit", new { text = "draft" }, mutation: true);
        Assert.Equal(3, result.GetProperty("revision").GetInt32());
        Assert.False(string.IsNullOrEmpty(sent.GetProperty("operation_id").GetString()));
        Assert.True(client.IsConnected);
        Assert.Equal(1, output.RequestCount);
    }

    [Fact]
    public async Task DomainFailureDoesNotDisconnectOrRetryTheOperation()
    {
        var input = new InputPipe();
        var output = new OutputPipe(message => { if (message.GetProperty("type").GetString() == "request") input.Send(Response(message, false)); });
        Hello(input);
        await using var client = new BridgeClient(input, output, SessionId);
        await client.ConnectAsync();
        var failure = await Assert.ThrowsAsync<BridgeProtocolException>(() => client.RequestAsync("documents.edit", new { }, mutation: true));
        Assert.Equal("revision_conflict", failure.Code);
        Assert.True(client.IsConnected);
        Assert.Equal(1, output.RequestCount);
    }

    [Fact]
    public async Task UncertainTimeoutDisablesCommandsAndNeverAutomaticallyRetries()
    {
        var input = new InputPipe();
        var output = new OutputPipe(_ => { });
        Hello(input);
        await using var client = new BridgeClient(input, output, SessionId);
        await client.ConnectAsync();
        await Assert.ThrowsAsync<TimeoutException>(() => client.RequestAsync("documents.edit", new { }, mutation: true, timeout: TimeSpan.FromMilliseconds(30)));
        Assert.False(client.IsConnected);
        await Assert.ThrowsAsync<IOException>(() => client.RequestAsync("documents.rows", new { }));
        Assert.Equal(1, output.RequestCount);
    }

    [Fact]
    public async Task HostEofDisablesCommandsAndNotifiesTheWindow()
    {
        var input = new InputPipe();
        var output = new OutputPipe(_ => { });
        Hello(input);
        await using var client = new BridgeClient(input, output, SessionId);
        var disconnected = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        client.Disconnected += reason => disconnected.TrySetResult(reason);
        await client.ConnectAsync();
        input.CloseHost();
        Assert.NotEmpty(await disconnected.Task.WaitAsync(TimeSpan.FromSeconds(2)));
        Assert.False(client.IsConnected);
    }

    [Fact]
    public async Task IncorrectHostSessionRejectsHandshake()
    {
        var input = new InputPipe();
        Hello(input, "wrong-session");
        await using var client = new BridgeClient(input, new OutputPipe(_ => { }), SessionId);
        await Assert.ThrowsAsync<IOException>(() => client.ConnectAsync());
        Assert.False(client.IsConnected);
    }

    [Fact]
    public async Task WrongOperationIdentityDisablesTheConnectionBeforeAcceptingResult()
    {
        var input = new InputPipe();
        var output = new OutputPipe(message => { if (message.GetProperty("type").GetString() == "request") input.Send(Response(message, operationOverride: "wrong-operation")); });
        Hello(input);
        await using var client = new BridgeClient(input, output, SessionId);
        await client.ConnectAsync();
        await Assert.ThrowsAsync<IOException>(() => client.RequestAsync("documents.edit", new { }, mutation: true));
        Assert.False(client.IsConnected);
    }

    [Theory]
    [InlineData(1024, "documents.edit")]
    [InlineData(BridgeProtocol.MaxFrameBytes, "invalid method")]
    public async Task InvalidHandshakeLimitsOrCapabilitiesNeverEnableCommands(int frameLimit, string capability)
    {
        var input = new InputPipe();
        Hello(input, frameLimit: frameLimit, capability: capability);
        await using var client = new BridgeClient(input, new OutputPipe(_ => { }), SessionId);
        await Assert.ThrowsAsync<BridgeProtocolException>(() => client.ConnectAsync());
        Assert.False(client.IsConnected);
    }

    [Theory]
    [InlineData("unknown_request")]
    [InlineData("duplicate_response")]
    [InlineData("unnegotiated_minor")]
    public async Task InvalidResponseCorrelationOrVersionClosesSession(string scenario)
    {
        var input = new InputPipe();
        var output = new OutputPipe(message =>
        {
            if (message.GetProperty("type").GetString() != "request") return;
            input.Send(Response(message, requestOverride: scenario == "unknown_request" ? "unrequested-id" : null,
                minor: scenario == "unnegotiated_minor" ? 1 : 0));
            if (scenario == "duplicate_response") input.Send(Response(message));
        });
        Hello(input);
        await using var client = new BridgeClient(input, output, SessionId);
        var disconnected = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        client.Disconnected += reason => disconnected.TrySetResult(reason);
        await client.ConnectAsync();
        try { await client.RequestAsync("documents.edit", new { }, mutation: true); }
        catch (IOException) { }
        await disconnected.Task.WaitAsync(TimeSpan.FromSeconds(10));
        Assert.False(client.IsConnected);
        Assert.Equal(1, output.RequestCount);
    }

    [Fact]
    public async Task EventGapRequiresFreshSessionAndDoesNotApplyTheMissingRange()
    {
        var input = new InputPipe();
        Hello(input);
        await using var client = new BridgeClient(input, new OutputPipe(_ => { }), SessionId);
        var received = 0;
        var disconnected = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        client.EventReceived += _ => received++;
        client.Disconnected += reason => disconnected.TrySetResult(reason);
        await client.ConnectAsync();
        foreach (var sequence in new[] { 1, 1, 3 })
            input.Send(JsonSerializer.SerializeToElement(new
            {
                type = "event", protocol_major = 1, protocol_minor = 0, session_id = SessionId,
                @event = "tasks.changed", stream_id = "task-1", sequence, payload = new { },
            }));
        await disconnected.Task.WaitAsync(TimeSpan.FromSeconds(10));
        Assert.Equal(1, received);
        Assert.False(client.IsConnected);
    }
}
