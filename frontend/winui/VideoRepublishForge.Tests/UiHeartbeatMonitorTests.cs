using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class UiHeartbeatMonitorTests
{
    [Fact]
    public void ReportsStartBeforeRecoveryAndDoesNotFloodWhileStalled()
    {
        var monitor = new UiHeartbeatMonitor();
        Assert.Null(monitor.Poll(3500, 1000));
        Assert.Equal(new UiStallReport(2501, false), monitor.Poll(3501, 1000));
        Assert.Null(monitor.Poll(8000, 1000));
        Assert.Equal(new UiStallReport(7100, true), monitor.Poll(8200, 8100));
        Assert.Null(monitor.Poll(8500, 8100));
        Assert.Equal(new UiStallReport(2600, false), monitor.Poll(10700, 8100));
    }

    [Fact]
    public void ZeroUptimeIsAValidBeatAndDurationsStayInsideHostBudget()
    {
        var monitor = new UiHeartbeatMonitor();
        Assert.Equal(new UiStallReport(3_600_000, false), monitor.Poll(9_000_000, 0));
        Assert.Null(monitor.Poll(9_000_100, 0));
        Assert.Equal(new UiStallReport(3_600_000, true), monitor.Poll(9_000_200, 9_000_150));
    }
}
