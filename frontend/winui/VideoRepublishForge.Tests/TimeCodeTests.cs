using VideoRepublishForge.Contracts;
using Xunit;

namespace VideoRepublishForge.Tests;

public class TimeCodeTests
{
    [Theory]
    [InlineData(0, "00:00:00,000")]
    [InlineData(1, "00:00:00,001")]
    [InlineData(61_001, "00:01:01,001")]
    [InlineData(3_723_004, "01:02:03,004")]
    [InlineData(-10, "00:00:00,000")]
    public void Format_ProducesSrtTimeCodes(int milliseconds, string expected)
    {
        Assert.Equal(expected, TimeCode.Format(milliseconds));
    }

    [Theory]
    [InlineData("00:00:00,000", 0)]
    [InlineData("01:02:03,004", 3_723_004)]
    [InlineData(" 00:00:01.500 ", 1_500)]
    public void TryParse_AcceptsValidTimeCodes(string text, int expected)
    {
        Assert.True(TimeCode.TryParse(text, out var ms));
        Assert.Equal(expected, ms);
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("1:2:3")]
    [InlineData("00:61:00,000")]
    [InlineData("00:00:61,000")]
    [InlineData("00:00:01,5")]
    [InlineData("aa:bb:cc,ddd")]
    [InlineData("-1:00:00,000")]
    [InlineData("999999:00:00,000")]
    public void TryParse_RejectsInvalidTimeCodes(string? text)
    {
        Assert.False(TimeCode.TryParse(text, out _));
    }

    [Fact]
    public void FormatThenParse_RoundTrips()
    {
        foreach (var ms in new[] { 0, 999, 1_000, 59_999, 3_599_999, 86_399_999 })
        {
            Assert.True(TimeCode.TryParse(TimeCode.Format(ms), out var parsed));
            Assert.Equal(ms, parsed);
        }
    }
}
