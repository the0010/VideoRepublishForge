using VideoRepublishForge.Frontend.ViewModels;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>Refreshing only a stretch of the window (what is visible while a translation runs).</summary>
public sealed class IncrementalRowsRangeTests
{
    private sealed class Row
    {
        public Row(string id, string text) { Id = id; Text = text; }
        public string Id { get; }
        public string Text { get; set; }
    }

    private static IncrementalRows<Row> Window(int count, out long generation)
    {
        var rows = new IncrementalRows<Row>(row => row.Id, (existing, fresh) => existing.Text = fresh.Text);
        generation = rows.Reset(0);
        rows.TryAppend(generation, 0, Enumerable.Range(1, count).Select(n => new Row($"r{n}", $"old {n}")).ToList(), count, count);
        return rows;
    }

    [Fact]
    public void AStretchIsUpdatedInPlace()
    {
        var rows = Window(10, out var generation);
        var kept = rows.Items[4];
        var fresh = new List<Row> { new("r4", "new 4"), new("r5", "new 5"), new("r6", "new 6") };
        Assert.Equal(RefreshResult.Updated, rows.RefreshRange(generation, 3, fresh, total: 10));
        Assert.Same(kept, rows.Items[4]);
        Assert.Equal(new[] { "old 3", "new 4", "new 5", "new 6", "old 7" }, rows.Items.Skip(2).Take(5).Select(row => row.Text));
    }

    [Fact]
    public void AShiftedStretchChangesNothingAndAsksForAFullRefresh()
    {
        var rows = Window(10, out var generation);
        var fresh = new List<Row> { new("r5", "x"), new("r6", "y") };
        Assert.Equal(RefreshResult.Rebuilt, rows.RefreshRange(generation, 3, fresh, 9));
        Assert.Equal("old 4", rows.Items[3].Text);
        Assert.Equal(10, rows.Total);
    }

    [Fact]
    public void AStretchOutsideTheWindowAsksForAFullRefresh()
    {
        var rows = Window(5, out var generation);
        Assert.Equal(RefreshResult.Rebuilt, rows.RefreshRange(generation, 4, new List<Row> { new("r5", "a"), new("r6", "b") }, 6));
    }

    [Fact]
    public void AStaleStretchIsIgnored()
    {
        var rows = Window(5, out var generation);
        rows.Reset(0);
        Assert.Equal(RefreshResult.Stale, rows.RefreshRange(generation, 0, new List<Row> { new("r1", "a") }, 5));
    }
}
