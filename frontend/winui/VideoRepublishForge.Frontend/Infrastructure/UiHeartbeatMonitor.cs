namespace VideoRepublishForge.Frontend.Infrastructure;

internal readonly record struct UiStallReport(int DurationMs, bool Recovered);

/// <summary>Reports one stall start and one recovery, without touching a window or any input state.</summary>
internal sealed class UiHeartbeatMonitor
{
    private long? _stalledSince;
    public UiStallReport? Poll(long now, long lastBeat)
    {
        if (_stalledSince is { } since)
        {
            if (lastBeat <= since) return null;
            _stalledSince = null;
            return new UiStallReport((int)Math.Clamp(lastBeat - since, 100, 3_600_000), true);
        }
        if (now - lastBeat <= 2500) return null;
        _stalledSince = lastBeat;
        return new UiStallReport((int)Math.Clamp(now - lastBeat, 100, 3_600_000), false);
    }
}
