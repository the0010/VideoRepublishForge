using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class PendingSavesTests
{
    [Fact]
    public async Task ClosingWaitsForEachPageBeforeStartingTheNextAndContinuesAfterAFailure()
    {
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var calls = new List<string>();
        PendingSaves.Register(async () =>
        {
            calls.Add("first");
            await release.Task;
            calls.Add("first saved");
        });
        PendingSaves.Register(() =>
        {
            calls.Add("failed");
            throw new InvalidOperationException("refused write");
        });
        PendingSaves.Register(() =>
        {
            calls.Add("last saved");
            return Task.CompletedTask;
        });

        var closing = PendingSaves.FlushAllAsync(TimeSpan.FromSeconds(5));
        try
        {
            Assert.Equal(new[] { "first" }, calls);
            Assert.False(closing.IsCompleted);
        }
        finally { release.TrySetResult(); }
        await closing;
        Assert.Equal(new[] { "first", "first saved", "failed", "last saved" }, calls);
    }
}
