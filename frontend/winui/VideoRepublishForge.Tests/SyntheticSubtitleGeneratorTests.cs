using VideoRepublishForge.Contracts;
using Xunit;

namespace VideoRepublishForge.Tests;

public class SyntheticSubtitleGeneratorTests
{
    [Theory]
    [InlineData(1_000)]
    [InlineData(10_000)]
    [InlineData(50_000)]
    public void Generate_ReturnsRequestedCountWithStableUniqueIds(int count)
    {
        var rows = SyntheticSubtitleGenerator.Generate(count);

        Assert.Equal(count, rows.Count);
        Assert.Equal(count, rows.Select(r => r.Id).Distinct().Count());
        for (var i = 0; i < rows.Count; i++)
        {
            Assert.Equal(i + 1, rows[i].Number);
            Assert.Equal(i + 1, rows[i].Id);
        }
    }

    [Fact]
    public void SupportedCounts_MatchThePlan()
    {
        Assert.Equal(new[] { 1_000, 10_000, 50_000 }, SyntheticSubtitleGenerator.SupportedCounts.ToArray());
    }

    [Fact]
    public void Generate_IsDeterministicForTheSameSeed()
    {
        var first = SyntheticSubtitleGenerator.Generate(2_000, seed: 7);
        var second = SyntheticSubtitleGenerator.Generate(2_000, seed: 7);

        Assert.Equal(first, second);
    }

    [Fact]
    public void Generate_DiffersForDifferentSeeds()
    {
        var first = SyntheticSubtitleGenerator.Generate(500, seed: 1);
        var second = SyntheticSubtitleGenerator.Generate(500, seed: 2);

        Assert.NotEqual(first, second);
    }

    [Fact]
    public void Generate_ContainsEveryContentCategoryFrom1000Rows()
    {
        var rows = SyntheticSubtitleGenerator.Generate(1_000);

        Assert.Contains(rows, r => r.Translation.Length == 0);
        Assert.Contains(rows, r => r.Source.Contains('\n'));
        Assert.Contains(rows, r => r.Source.Length >= 200);
        Assert.Contains(rows, r => !r.HasValidTimeCode);
        Assert.Contains(rows, r => r.Source.Any(c => c > 0x2E80) && r.Source.Any(c => c < 0x80));
    }

    [Fact]
    public void Generate_OnlyTheDesignatedRowsHaveInvalidTimeCodes()
    {
        var rows = SyntheticSubtitleGenerator.Generate(5_000);

        foreach (var row in rows)
        {
            Assert.Equal(row.Number % 97 != 50, row.HasValidTimeCode);
        }
    }

    [Fact]
    public void Generate_ValidRowsAreOrderedAndNonNegative()
    {
        var rows = SyntheticSubtitleGenerator.Generate(5_000);
        var previousStart = -1;

        foreach (var row in rows)
        {
            Assert.True(row.StartMs > previousStart);
            Assert.True(row.StartMs >= 0);
            previousStart = row.StartMs;
        }
    }

    [Theory]
    [InlineData(0)]
    [InlineData(-5)]
    [InlineData(SyntheticSubtitleGenerator.MaxCount + 1)]
    public void Generate_RejectsOutOfRangeCounts(int count)
    {
        Assert.Throws<ArgumentOutOfRangeException>(() => SyntheticSubtitleGenerator.Generate(count));
    }
}
