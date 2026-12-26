using System.Collections.Specialized;
using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class LogBufferTests
{
    [Fact]
    public void AppendsLinesIncrementallyAndSplitsOnAnyLineBreak()
    {
        var log = new LogBuffer();
        var changes = new List<NotifyCollectionChangedAction>();
        log.Items.CollectionChanged += (_, e) => changes.Add(e.Action);
        Assert.Equal(1, log.Append("one"));
        Assert.Equal(3, log.Append("two\r\nthree\rfour\n"));
        Assert.Equal(new[] { "one", "two", "three", "four" }, log.Items);
        Assert.All(changes, action => Assert.Equal(NotifyCollectionChangedAction.Add, action));   // nothing was rebuilt
        Assert.Equal(4, log.TotalAppended);
    }

    [Fact]
    public void TrailingLineBreakAddsNoEmptyLineButInnerBlankLinesStay()
    {
        var log = new LogBuffer();
        log.Append("a\n\nb\n");
        Assert.Equal(new[] { "a", "", "b" }, log.Items);
        Assert.Equal(0, log.Append(""));
        Assert.Equal(0, log.Append(null));
        Assert.Equal(3, log.Count);
    }

    [Fact]
    public void NeverHoldsMoreThanTheCapacityAndDropsTheOldest()
    {
        var log = new LogBuffer(5);
        for (var i = 1; i <= 8; i++) log.Append("line " + i);
        Assert.Equal(5, log.Count);
        Assert.Equal("line 4", log.Items[0]);
        Assert.Equal("line 8", log.Items[^1]);
        Assert.Equal(3, log.Dropped);
        Assert.Equal(8, log.TotalAppended);
    }

    [Fact]
    public void ABurstLargerThanTheCapacityKeepsTheNewestLines()
    {
        var log = new LogBuffer(3);
        log.AppendRange(Enumerable.Range(1, 10).Select(i => "x" + i));
        Assert.Equal(new[] { "x8", "x9", "x10" }, log.Items);
        Assert.Equal(7, log.Dropped);
    }

    [Fact]
    public void ColourEscapeSequencesAreRemoved()
    {
        var log = new LogBuffer();
        log.Append("\u001b[31mred\u001b[0m and \u001b[1;32mgreen\u001b[0m");
        Assert.Equal(new[] { "red and green" }, log.Items);
    }

    [Fact]
    public void ClearEmptiesTheListButKeepsCounting()
    {
        var log = new LogBuffer();
        log.Append("a");
        log.Clear();
        Assert.Equal(0, log.Count);
        log.Append("b");
        Assert.Equal(2, log.TotalAppended);
        Assert.Equal("b", log.ToText());
    }

    [Fact]
    public void ToTextJoinsTheLines()
    {
        var log = new LogBuffer();
        log.Append("a\nb");
        Assert.Equal("a" + Environment.NewLine + "b", log.ToText());
    }

    [Theory]
    [InlineData(0, 100, 100, true)]      // everything fits
    [InlineData(0, 100, 400, false)]     // at the top of a long list
    [InlineData(300, 100, 400, true)]    // exactly at the end
    [InlineData(280, 100, 400, true)]    // within the tolerance
    [InlineData(200, 100, 400, false)]   // scrolled up
    public void FollowingTheEndIsDecidedByTheScrollPosition(double offset, double viewport, double extent, bool atTail)
    {
        Assert.Equal(atTail, LogBuffer.IsAtTail(offset, viewport, extent));
    }
}
