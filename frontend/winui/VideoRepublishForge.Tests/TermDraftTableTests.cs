using VideoRepublishForge.Frontend.ViewModels;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>The term table draft: rule key normalisation (same as the host), conflict marks, ordering, search and the saved payload.</summary>
public sealed class TermDraftTableTests
{
    private static (string Source, string Target, bool Enable) R(string source, string target = "x", bool enable = true) => (source, target, enable);

    private static TermDraftTable Glossary(params (string Source, string Target, bool Enable)[] rows)
    {
        var table = new TermDraftTable("glossary", ordered: true, warnEmptyTarget: true);
        table.Load(rows, "digest-1");
        return table;
    }

    private static TermDraftTable Nouns(params (string Source, string Target, bool Enable)[] rows)
    {
        var table = new TermDraftTable("proper_nouns", ordered: false, warnEmptyTarget: false);
        table.Load(rows, "digest-2");
        return table;
    }

    // ---- rule_key: the results are what core.terms.matching.rule_key (trim + NFC + casefold) returns in Python ------------

    public static IEnumerable<object[]> RuleKeyCases()
    {
        yield return new object[] { "Wembuu", "wembuu" };
        yield return new object[] { "  Wembuu  ", "wembuu" };
        yield return new object[] { "Straße", "strasse" };                       // sharp s folds to ss
        yield return new object[] { "STRASSE", "strasse" };
        yield return new object[] { "ẞ", "ss" };                                 // capital sharp s
        yield return new object[] { "İstanbul", "i̇stanbul" };              // dotted capital I folds to i + combining dot
        yield return new object[] { "ISTANBUL", "istanbul" };
        yield return new object[] { "ΣΊΣΥΦΟΣ", "σίσυφοσ" };   // every sigma folds to the medial one
        yield return new object[] { "ς", "σ" };                             // final sigma
        yield return new object[] { "ſ", "s" };                                  // long s
        yield return new object[] { "ﬃ", "ffi" };                                // ligature
        yield return new object[] { "Å", "å" };                             // angstrom sign: NFC first, then lower case
        yield return new object[] { "Å", "å" };                            // A + combining ring = a with ring
        yield return new object[] { "", "" };
        yield return new object[] { "   ", "" };
    }

    [Theory]
    [MemberData(nameof(RuleKeyCases))]
    public void RuleKeyMatchesTheHost(string source, string expected) => Assert.Equal(expected, TermDraftTable.RuleKey(source));

    [Fact]
    public void ComposedAndDecomposedSpellingsAreTheSameKey() =>
        Assert.Equal(TermDraftTable.RuleKey("é"), TermDraftTable.RuleKey("é"));

    // ---- conflicts ---------------------------------------------------------------------------------------------------------

    [Fact]
    public void RowsWithTheSameKeyAreMarkedAndKept()
    {
        var table = Nouns(R("Wembuu"), R("other"), R(" wembuu "), R("WEMBUU"));
        Assert.Equal(4, table.Count);                                         // nothing is merged or dropped
        Assert.Equal((3, 1), table.Conflicts);
        Assert.Contains("第 3、4 行", table.All[0].Mark);
        Assert.Contains("第 1、4 行", table.All[2].Mark);
        Assert.Equal(string.Empty, table.All[1].Mark);
        Assert.Contains("3 条", table.ConflictSummary);
        Assert.Contains("1 组", table.ConflictSummary);
    }

    [Fact]
    public void AnEmptySourceIsNeverAConflict()
    {
        var table = Nouns(R(""), R(" "), R("a"));
        Assert.Equal((0, 0), table.Conflicts);
        Assert.Equal(string.Empty, table.ConflictSummary);
    }

    [Fact]
    public void EditingASourceRecomputesTheMarks()
    {
        var table = Nouns(R("alpha"), R("beta"));
        Assert.Equal((0, 0), table.Conflicts);
        table.All[1].Source = "ALPHA";
        Assert.Equal((2, 1), table.Conflicts);
        Assert.NotEqual(string.Empty, table.All[0].Mark);
        table.All[1].Source = "beta";
        Assert.Equal((0, 0), table.Conflicts);
        Assert.Equal(string.Empty, table.All[0].Mark);
    }

    // ---- Q4: the empty replacement target ----------------------------------------------------------------------------------

    [Fact]
    public void AReplacementWithoutATargetWarnsInlineButCanStillBeSaved()
    {
        var table = Glossary(R("teh", ""), R("recieve", "receive"));
        Assert.Contains("目标为空", table.All[0].Warning);
        Assert.True(table.All[0].HasNote);
        Assert.Equal(string.Empty, table.All[1].Warning);
        Assert.Equal(-1, table.FirstEmptySource());                       // only an empty SOURCE blocks the save
        Assert.Equal(2, table.Payload().Count);
        table.All[0].Target = "the";
        Assert.Equal(string.Empty, table.All[0].Warning);
    }

    [Fact]
    public void AProperNounMayHaveAnEmptyTargetWithoutAWarning()
    {
        var table = Nouns(R("Wembuu", ""));
        Assert.Equal(string.Empty, table.All[0].Warning);
        Assert.False(table.All[0].HasNote);
    }

    [Fact]
    public void ARowWithoutASourceHasNoTargetWarning()
    {
        var table = Glossary(R("", ""));
        Assert.Equal(string.Empty, table.All[0].Warning);
        Assert.Equal(0, table.FirstEmptySource());
    }

    [Fact]
    public void ConflictAndWarningShareTheNoteOfARow()
    {
        var table = Glossary(R("a", ""), R("A", "b"));
        Assert.Contains("重复", table.All[0].Note);
        Assert.Contains("目标为空", table.All[0].Note);
    }

    // ---- dirty, load, add, remove ---------------------------------------------------------------------------------------------

    [Fact]
    public void LoadingIsCleanAndAnyEditMakesItDirty()
    {
        var table = Glossary(R("a"));
        Assert.False(table.Dirty);
        Assert.Equal("digest-1", table.BaseDigest);
        table.All[0].Target = "changed";
        Assert.True(table.Dirty);
        table.Load(new[] { R("a") }, "digest-3");
        Assert.False(table.Dirty);
        Assert.Equal("digest-3", table.BaseDigest);
    }

    [Fact]
    public void ChangedIsRaisedForEveryKindOfEdit()
    {
        var table = Glossary(R("a"), R("b"));
        var count = 0;
        table.Changed += () => count++;
        table.All[0].Enable = false;
        table.All[0].Target = "t";
        table.All[0].Source = "z";
        table.AddRow();
        table.Remove(new[] { table.All[1] });
        Assert.True(count >= 5);
    }

    [Fact]
    public void AddRowAppendsAnEmptyEnabledRowAndClearsTheSearch()
    {
        var table = Glossary(R("a"), R("b"));
        table.Query = "b";
        Assert.Equal(1, table.Matched);
        var row = table.AddRow();
        Assert.Equal(string.Empty, table.Query);
        Assert.Equal(3, table.Matched);
        Assert.Same(row, table.Visible[^1]);
        Assert.True(row.Enable);
        Assert.Equal(3, row.Number);
        Assert.True(table.Dirty);
        Assert.Equal(2, table.FirstEmptySource());
    }

    [Fact]
    public void RemovingRowsRenumbersAndRecomputesMarks()
    {
        var table = Nouns(R("a"), R("A"), R("c"));
        Assert.Equal(2, table.Remove(new[] { table.All[1], table.All[2] }));
        Assert.Equal(1, table.Count);
        Assert.Equal(1, table.All[0].Number);
        Assert.Equal(string.Empty, table.All[0].Mark);
        Assert.Equal(0, table.Remove(new[] { new TermDraftRow() }));         // a row of another table is ignored
    }

    // ---- order ----------------------------------------------------------------------------------------------------------------

    [Fact]
    public void MovingSwapsNeighboursAndRenumbers()
    {
        var table = Glossary(R("a"), R("b"), R("c"));
        var b = table.All[1];
        Assert.Null(table.Move(b, -1));
        Assert.Equal(new[] { "b", "a", "c" }, table.All.Select(row => row.Source));
        Assert.Equal(new[] { 1, 2, 3 }, table.All.Select(row => row.Number));
        Assert.Null(table.Move(b, -1));                                       // already first: nothing happens, no error
        Assert.Equal("b", table.All[0].Source);
        Assert.True(table.Dirty);
    }

    [Fact]
    public void AProperNounTableCannotBeMoved()
    {
        var table = Nouns(R("a"), R("b"));
        Assert.NotNull(table.Move(table.All[0], 1));
        Assert.Equal("a", table.All[0].Source);
    }

    [Fact]
    public void MovingWhileSearchingIsRefused()
    {
        var table = Glossary(R("apple"), R("banana"));
        table.Query = "an";
        Assert.NotNull(table.Move(table.Visible[0], -1));
        Assert.Equal("apple", table.All[0].Source);
    }

    // ---- search and the enable column ------------------------------------------------------------------------------------------

    [Fact]
    public void SearchFiltersSourceAndTargetWithoutChangingTheDraft()
    {
        var table = Glossary(R("apple", "苹果"), R("banana", "香蕉"), R("cherry", "樱桃"));
        table.Query = "  AN ";
        Assert.Equal(new[] { "banana" }, table.Visible.Select(row => row.Source));
        table.Query = "樱";
        Assert.Equal(new[] { "cherry" }, table.Visible.Select(row => row.Source));
        Assert.Equal(3, table.Count);
        Assert.False(table.Dirty);
        Assert.Contains("匹配 1 条", table.CountText);
        table.Query = "";
        Assert.Equal(3, table.Matched);
        Assert.DoesNotContain("匹配", table.CountText);
    }

    [Fact]
    public void RowNumbersStayThePositionInTheWholeTableWhileSearching()
    {
        var table = Glossary(R("apple"), R("banana"), R("cherry"));
        table.Query = "cherry";
        Assert.Equal(3, table.Visible[0].Number);
    }

    [Fact]
    public void TheEnableHeaderIsTriState()
    {
        var table = Glossary(R("a", "x", true), R("b", "x", true));
        Assert.True(table.AllEnabled);
        table.All[0].Enable = false;
        Assert.Null(table.AllEnabled);
        table.All[1].Enable = false;
        Assert.False(table.AllEnabled);
        table.SetAllEnabled(true);
        Assert.True(table.AllEnabled);
        Assert.True(table.Dirty);
    }

    [Fact]
    public void SetAllEnabledOnAnEmptyTableChangesNothing()
    {
        var table = Glossary();
        table.SetAllEnabled(false);
        Assert.False(table.Dirty);
        Assert.True(table.AllEnabled);
    }

    // ---- import --------------------------------------------------------------------------------------------------------------------

    [Fact]
    public void ImportReplaceThrowsAwayTheOldRowsButStaysADraft()
    {
        var table = Glossary(R("old"));
        Assert.Equal(2, table.ImportReplace(new[] { R("n1"), R("n2") }));
        Assert.Equal(new[] { "n1", "n2" }, table.All.Select(row => row.Source));
        Assert.True(table.Dirty);
        Assert.Equal("digest-1", table.BaseDigest);                           // the save is still checked against the table that was loaded
    }

    [Fact]
    public void ImportAppendSkipsSourcesAlreadyThereByKey()
    {
        var table = Nouns(R("Wembuu"));
        var (added, skipped) = table.ImportAppend(new[] { R(" wembuu "), R("new"), R("NEW") });
        Assert.Equal((1, 2), (added, skipped));
        Assert.Equal(new[] { "Wembuu", "new" }, table.All.Select(row => row.Source));
    }

    // ---- payload ---------------------------------------------------------------------------------------------------------------------

    [Fact]
    public void ThePayloadIsTrimmedAndInTableOrder()
    {
        var table = Glossary(R(" b ", " 2 ", false), R("a", "1"));
        Assert.Equal(new[] { ("b", "2", false), ("a", "1", true) }, table.Payload());
    }
}
