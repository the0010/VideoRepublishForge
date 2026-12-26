using VideoRepublishForge.Frontend.ViewModels;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>The growing window of subtitle rows (Q7 option A): host cursors, full counts, stale answers, jumping and refreshing.</summary>
public sealed class IncrementalRowsTests
{
    private sealed class Row
    {
        public Row(string id, string text) { Id = id; Text = text; }
        public string Id { get; }
        public string Text { get; set; }
    }

    private static IncrementalRows<Row> Create() => new(row => row.Id, (existing, fresh) => existing.Text = fresh.Text);

    private static List<Row> Rows(int first, int count) => Enumerable.Range(first, count).Select(n => new Row($"r{n}", $"text {n}")).ToList();

    [Fact]
    public void AppendingFollowsTheHostCursor()
    {
        var rows = Create();
        var generation = rows.Reset(0);
        Assert.True(rows.TryAppend(generation, 0, Rows(1, 200), total: 450, nextOffset: 200));
        Assert.Equal(200, rows.Cursor);
        Assert.True(rows.HasMore);
        Assert.True(rows.TryAppend(generation, 200, Rows(201, 200), 450, 400));
        Assert.True(rows.TryAppend(generation, 400, Rows(401, 50), 450, 450));
        Assert.Equal(450, rows.Items.Count);
        Assert.False(rows.HasMore);
    }

    [Fact]
    public void AShortPageIsNotSkipped()
    {
        // The host cut the page at its byte budget: 37 rows although 200 were asked for. The next request starts at ITS cursor.
        var rows = Create();
        var generation = rows.Reset(0);
        Assert.True(rows.TryAppend(generation, 0, Rows(1, 37), total: 100, nextOffset: 37));
        Assert.Equal(37, rows.Cursor);
        Assert.True(rows.HasMore);
        Assert.False(rows.TryAppend(generation, 200, Rows(201, 10), 100, 210));   // a request that skipped ahead is refused
        Assert.True(rows.TryAppend(generation, 37, Rows(38, 63), 100, 100));
        Assert.Equal(100, rows.Items.Count);
        Assert.False(rows.HasMore);
    }

    [Fact]
    public void LoadingStopsWhenTheHostHasNoMoreRows()
    {
        var rows = Create();
        var generation = rows.Reset(0);
        rows.TryAppend(generation, 0, Rows(1, 5), total: 5, nextOffset: 5);
        Assert.False(rows.HasMore);
    }

    [Fact]
    public void AnEmptyAnswerEndsTheLoadingEvenIfTheCountSaysMore()
    {
        var rows = Create();
        var generation = rows.Reset(0);
        rows.TryAppend(generation, 0, Rows(1, 3), total: 10, nextOffset: 3);
        Assert.True(rows.HasMore);
        Assert.True(rows.TryAppend(generation, 3, new List<Row>(), total: 10, nextOffset: 3));
        Assert.False(rows.HasMore);   // no endless asking of a host that disagrees with itself
    }

    [Fact]
    public void AnAnswerFromBeforeAResetIsDropped()
    {
        var rows = Create();
        var first = rows.Reset(0);
        var second = rows.Reset(0);   // for example the filter changed
        Assert.False(rows.TryAppend(first, 0, Rows(1, 10), 10, 10));
        Assert.Empty(rows.Items);
        Assert.True(rows.TryAppend(second, 0, Rows(1, 10), 10, 10));
        Assert.Equal(10, rows.Items.Count);
    }

    [Fact]
    public void ResetStartsAnEmptyWindowAtTheGivenOffset()
    {
        var rows = Create();
        var generation = rows.Reset(0);
        rows.TryAppend(generation, 0, Rows(1, 10), 500, 10);
        generation = rows.Reset(240);
        Assert.Empty(rows.Items);
        Assert.Equal(240, rows.Start);
        Assert.Equal(240, rows.Cursor);
        Assert.True(rows.HasPrevious);
        Assert.True(rows.TryAppend(generation, 240, Rows(241, 100), 500, 340));
        Assert.Equal("r241", rows.Items[0].Id);
    }

    [Fact]
    public void PrependingNeedsRowsThatEndWhereTheWindowStarts()
    {
        var rows = Create();
        var generation = rows.Reset(100);
        rows.TryAppend(generation, 100, Rows(101, 50), 500, 150);
        Assert.False(rows.TryPrepend(generation, 0, Rows(1, 90), 500));      // ends at 90, the window starts at 100
        Assert.True(rows.TryPrepend(generation, 0, Rows(1, 100), 500));
        Assert.Equal(0, rows.Start);
        Assert.False(rows.HasPrevious);
        Assert.Equal(150, rows.Items.Count);
        Assert.Equal("r1", rows.Items[0].Id);
        Assert.Equal("r101", rows.Items[100].Id);
        Assert.Equal(150, rows.Cursor);   // the end of the window did not move
    }

    [Fact]
    public void AStalePrependIsDropped()
    {
        var rows = Create();
        var old = rows.Reset(100);
        var current = rows.Reset(100);
        rows.TryAppend(current, 100, Rows(101, 10), 500, 110);
        Assert.False(rows.TryPrepend(old, 0, Rows(1, 100), 500));
        Assert.Equal(100, rows.Start);
    }

    [Fact]
    public void RefreshingTheSameRowsUpdatesThemInPlace()
    {
        var rows = Create();
        var generation = rows.Reset(0);
        rows.TryAppend(generation, 0, Rows(1, 3), 3, 3);
        var kept = rows.Items[1];
        var fresh = Rows(1, 3);
        fresh[1].Text = "translated";
        Assert.Equal(RefreshResult.Updated, rows.Refresh(generation, fresh, 3, 3));
        Assert.Same(kept, rows.Items[1]);   // the realized container and the selection survive
        Assert.Equal("translated", kept.Text);
    }

    [Fact]
    public void RefreshingDifferentRowsRebuildsTheWindow()
    {
        var rows = Create();
        var generation = rows.Reset(0);
        rows.TryAppend(generation, 0, Rows(1, 5), 5, 5);
        // Rows 2 and 3 were merged: the ids are different now.
        var fresh = new List<Row> { new("r1", "a"), new("r4", "b"), new("r5", "c") };
        Assert.Equal(RefreshResult.Rebuilt, rows.Refresh(generation, fresh, total: 3, nextOffset: 3));
        Assert.Equal(new[] { "r1", "r4", "r5" }, rows.Items.Select(row => row.Id));
        Assert.Equal(3, rows.Total);
        Assert.False(rows.HasMore);
    }

    [Fact]
    public void AStaleRefreshChangesNothing()
    {
        var rows = Create();
        var old = rows.Reset(0);
        var current = rows.Reset(0);
        rows.TryAppend(current, 0, Rows(1, 3), 3, 3);
        Assert.Equal(RefreshResult.Stale, rows.Refresh(old, Rows(1, 1), 1, 1));
        Assert.Equal(3, rows.Items.Count);
    }

    [Theory]
    [InlineData(1, 0)]
    [InlineData(10, 0)]
    [InlineData(21, 0)]
    [InlineData(22, 1)]
    [InlineData(500, 479)]
    public void AJumpStartsATwentyRowsAboveTheTarget(int rowNumber, int expectedStart) =>
        Assert.Equal(expectedStart, IncrementalRows<Row>.JumpStart(rowNumber));

    [Theory]
    [InlineData(0, 200, 0, 0)]
    [InlineData(150, 200, 0, 150)]
    [InlineData(500, 200, 300, 200)]
    public void ThePreviousRequestEndsAtTheWindowStart(int start, int pageRows, int offset, int limit)
    {
        var request = IncrementalRows<Row>.PreviousRequest(start, pageRows);
        Assert.Equal((offset, limit), (request.Offset, request.Limit));
        Assert.Equal(start, request.Offset + request.Limit);
    }

    [Fact]
    public void FindLooksOnlyInTheLoadedWindow()
    {
        var rows = Create();
        var generation = rows.Reset(0);
        rows.TryAppend(generation, 0, Rows(1, 10), 1000, 10);
        Assert.NotNull(rows.Find(row => row.Id == "r5"));
        Assert.Null(rows.Find(row => row.Id == "r500"));
    }
}
