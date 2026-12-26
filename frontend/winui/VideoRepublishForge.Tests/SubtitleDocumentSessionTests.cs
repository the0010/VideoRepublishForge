using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.ViewModels;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class SubtitleDocumentSessionTests
{
    private static SubtitleDocumentSession Session()
    {
        var session = new SubtitleDocumentSession();
        session.Load(new[] { new SubtitleRow(1, 1, 0, 1000, "first", ""), new SubtitleRow(2, 2, 1000, 2000, "second", "") });
        return session;
    }

    [Fact]
    public void DeletedRowRejectsLateResultAndUndoRestoresOriginalText()
    {
        var session = Session();
        var first = session.Visible[0];
        var batch = session.PrepareIncomingBatch(1);
        session.DeleteRows(new[] { first });
        Assert.Equal((0, 1), session.ApplyIncomingBatch(batch));
        session.Undo();
        Assert.Same(first, session.Visible[0]);
        Assert.Empty(first.Translation);
    }

    [Fact]
    public void LoadingNewDocumentRejectsOldBatchEvenWithSameRowIds()
    {
        var session = Session();
        var batch = session.PrepareIncomingBatch(1);
        session.Load(new[] { new SubtitleRow(1, 1, 0, 1000, "replacement", "") });
        var newBatch = session.PrepareIncomingBatch(1);
        Assert.Equal((0, 1), session.ApplyIncomingBatch(batch));
        Assert.Equal((1, 0), session.ApplyIncomingBatch(newBatch));
        Assert.Equal("replacement", session.Visible[0].Source);
    }

    [Fact]
    public void ResetRunInvalidatesAlreadyPreparedResults()
    {
        var session = Session();
        var batch = session.PrepareIncomingBatch(1);
        session.ResetIncomingCursor();
        Assert.Equal((0, 1), session.ApplyIncomingBatch(batch));
        Assert.Empty(session.Visible[0].Translation);
    }

    [Fact]
    public void AutomaticResultsAreAcceptedOnlyOnce()
    {
        var session = Session();
        var batch = session.PrepareIncomingBatch(1);
        Assert.Equal((1, 0), session.ApplyIncomingBatch(batch));
        Assert.Equal((0, 1), session.ApplyIncomingBatch(batch));
    }

    [Fact]
    public void DraftAndImeCompositionRejectAutomaticResults()
    {
        var session = Session();
        var batch = session.PrepareIncomingBatch(2);
        session.Visible[0].SetDraft("human");
        session.Visible[1].IsCompositionActive = true;
        Assert.Equal((0, 2), session.ApplyIncomingBatch(batch));
        Assert.Equal("human", session.Visible[0].Draft);
        Assert.Empty(session.Visible[1].Translation);
    }

    [Fact]
    public void EmptyFilterUpdatesAfterMachineResultsWithoutReplacingCollection()
    {
        var session = Session();
        session.Filter = SubtitleFilter.EmptyTranslation;
        var visible = session.Visible;
        var batch = session.PrepareIncomingBatch(2);
        Assert.Equal((2, 0), session.ApplyIncomingBatch(batch));
        Assert.Same(visible, session.Visible);
        Assert.Empty(visible);
    }

    [Fact]
    public void EmptyFilterTracksCommitUndoRedoAndPreservesOtherDraft()
    {
        var session = Session();
        session.Filter = SubtitleFilter.EmptyTranslation;
        var first = session.Visible[0];
        var second = session.Visible[1];
        first.SetDraft("committed");
        session.CommitDraft(first);
        Assert.Equal(new[] { second }, session.Visible);
        session.Undo();
        Assert.Equal(new[] { first, second }, session.Visible);
        session.Redo();
        Assert.Equal(new[] { second }, session.Visible);
        second.SetDraft("unsent");
        Assert.Equal("unsent", second.Draft);
    }

    [Fact]
    public void BatchFillMaintainsFilterAndUndoRestoresMembership()
    {
        var session = Session();
        session.Filter = SubtitleFilter.EmptyTranslation;
        var selection = session.Visible.ToArray();
        Assert.True(session.FillTranslations(selection, new[] { "one", "two" }).Ok);
        Assert.Empty(session.Visible);
        session.Undo();
        Assert.Equal(selection, session.Visible);
    }

    [Fact]
    public void UpdatingAnotherRowDoesNotRemoveAnEditorWithAnUnsubmittedDraft()
    {
        var session = Session();
        session.Filter = SubtitleFilter.EmptyTranslation;
        var first = session.Visible[0];
        var second = session.Visible[1];
        var incoming = session.PrepareIncomingBatch(1);
        second.SetDraft("still typing");
        Assert.Equal((1, 0), session.ApplyIncomingBatch(incoming));
        Assert.Equal(new[] { second }, session.Visible);
        Assert.Equal("still typing", second.Draft);
        Assert.DoesNotContain(first, session.Visible);
    }

    [Theory]
    [InlineData("first\rsecond")]
    [InlineData("first\r\nsecond")]
    [InlineData("first\nsecond")]
    public void EquivalentLineBreaksDoNotCreateDraft(string textboxText)
    {
        var row = new SubtitleRowViewModel(new SubtitleRow(1, 1, 0, 1000, "source", "first\nsecond"));
        row.SetDraft(textboxText);
        Assert.False(row.HasDraft);
    }
}
