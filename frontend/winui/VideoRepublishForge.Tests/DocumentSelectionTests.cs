using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>Opening a file and ticking it for batch actions are separate (the translation page's file list).</summary>
public sealed class DocumentSelectionTests
{
    private sealed class Doc(string id, bool isChecked)
    {
        public string Id { get; } = id;
        public bool Checked { get; set; } = isChecked;
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(true, true)]
    public void SelectAllChecksEmptyOrPartialSelectionAndClearsAFullSelection(bool first, bool second)
    {
        var shown = new[] { new Doc("a", first), new Doc("b", second) };
        DocumentSelection.ToggleAll(shown, d => d.Checked, (d, value) => d.Checked = value);
        Assert.All(shown, d => Assert.Equal(!(first && second), d.Checked));
    }

    [Fact]
    public void SelectAllOnlyChangesShownFilesAndAnEmptyListIsSafe()
    {
        var all = new[] { new Doc("a", true), new Doc("b", false), new Doc("c", false) };
        var shown = all.Where(d => d.Id == "b").ToList();
        DocumentSelection.ToggleAll(shown, d => d.Checked, (d, value) => d.Checked = value);
        Assert.Equal(new[] { true, true, false }, all.Select(d => d.Checked));
        DocumentSelection.ToggleAll(shown, d => d.Checked, (d, value) => d.Checked = value);
        Assert.Equal(new[] { true, false, false }, all.Select(d => d.Checked));
        DocumentSelection.ToggleAll(Array.Empty<Doc>(), d => d.Checked, (_, _) => Assert.Fail("Empty list has no files to change."));
    }

    [Fact]
    public void BatchTargetsAreTheTickedShownFilesWhetherOrNotTheOpenFileIsAmongThem()
    {
        var shown = new[] { new Doc("a", false), new Doc("b", true), new Doc("c", true), new Doc("d", false) };
        var openFile = "a";   // the open file is NOT ticked, and the batch must not silently include it
        var targets = DocumentSelection.BatchTargets(shown, d => d.Checked);
        Assert.Equal(new[] { "b", "c" }, targets.Select(d => d.Id));
        Assert.DoesNotContain(targets, d => d.Id == openFile);
    }

    [Fact]
    public void ATickedFileHiddenByAFilterIsNotTouched()
    {
        var all = new[] { new Doc("a", true), new Doc("b", true) };
        var shownAfterFilter = all.Where(d => d.Id == "b");
        Assert.Equal(new[] { "b" }, DocumentSelection.BatchTargets(shownAfterFilter, d => d.Checked).Select(d => d.Id));
    }

    [Fact]
    public void NothingTickedMeansNoBatchTargets()
    {
        Assert.Empty(DocumentSelection.BatchTargets(new[] { new Doc("a", false) }, d => d.Checked));
        Assert.Empty(DocumentSelection.BatchTargets(Array.Empty<Doc>(), d => d.Checked));
    }

    [Fact]
    public void SummaryIsAlwaysAvailableAndNamesTheCount()
    {
        Assert.Contains("勾选", DocumentSelection.Summary(0));
        Assert.Contains("3", DocumentSelection.Summary(3));
        Assert.Contains("1", DocumentSelection.Summary(1));
    }
}
