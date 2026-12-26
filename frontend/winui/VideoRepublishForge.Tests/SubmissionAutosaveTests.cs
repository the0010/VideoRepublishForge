using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

/// <summary>Q10: the autosave state machine of the submission form (debounce, one request at a time, revisions, late answers).</summary>
public sealed class SubmissionAutosaveTests
{
    [Fact]
    public void DebounceIsHalfASecondButNeverPostponesPastTheMaximumWait()
    {
        Assert.Equal(500, SubmissionAutosave.DelayMs(0));
        Assert.Equal(500, SubmissionAutosave.DelayMs(4000));
        Assert.Equal(300, SubmissionAutosave.DelayMs(4700));
        Assert.Equal(0, SubmissionAutosave.DelayMs(5000));
        Assert.Equal(0, SubmissionAutosave.DelayMs(60000));
        Assert.Equal(500, SubmissionAutosave.DelayMs(-5));
    }

    [Fact]
    public void LoadedFormIsCleanAndKnowsItsRevision()
    {
        var save = new SubmissionAutosave();
        save.Loaded(7);
        Assert.Equal(AutosaveState.Clean, save.State);
        Assert.Equal(7, save.ExpectedRevision);
        Assert.False(save.NeedsSave);
        Assert.False(save.Begin(1));          // nothing to send
        Assert.Equal(string.Empty, save.StatusText);
    }

    [Fact]
    public void EditThenSaveCarriesTheRevisionAndEndsSaved()
    {
        var save = new SubmissionAutosave();
        save.Loaded(3);
        save.Edited();
        Assert.Equal("有未保存的修改…", save.StatusText);
        Assert.True(save.Begin(editVersion: 1));
        Assert.Equal(AutosaveState.Saving, save.State);
        Assert.Equal(3, save.ExpectedRevision);
        Assert.True(save.Succeeded(currentEditVersion: 1, hostRevision: 4));
        Assert.Equal(AutosaveState.Saved, save.State);
        Assert.Equal(4, save.ExpectedRevision);     // the next save carries what the host answered
        Assert.Equal("已自动保存", save.StatusText);
    }

    [Fact]
    public void EditsWhileARequestRunsAreNotCalledSaved()
    {
        var save = new SubmissionAutosave();
        save.Loaded(1);
        save.Edited();
        Assert.True(save.Begin(1));
        save.Edited();                                  // the user keeps typing: version is 2 now
        Assert.True(save.IsSaving);
        Assert.False(save.Begin(2));                    // never two requests at once
        Assert.False(save.Succeeded(currentEditVersion: 2, hostRevision: 2));
        Assert.Equal(AutosaveState.Pending, save.State);
        Assert.True(save.NeedsSave);
        Assert.Equal(2, save.ExpectedRevision);
        Assert.True(save.Begin(2));
        Assert.True(save.Succeeded(2, 3));
    }

    [Fact]
    public void FailureKeepsTheReasonAndTheNextEditTriesAgain()
    {
        var save = new SubmissionAutosave();
        save.Loaded(1);
        save.Edited();
        save.Begin(1);
        save.Failed("后台服务未响应");
        Assert.Equal(AutosaveState.Failed, save.State);
        Assert.True(save.IsProblem);
        Assert.True(save.NeedsSave);
        Assert.Equal("保存失败：后台服务未响应", save.StatusText);
        Assert.Equal(1, save.ExpectedRevision);         // unchanged: nothing was accepted
        save.Edited();
        Assert.Equal(AutosaveState.Pending, save.State);
        Assert.True(save.Begin(2));
    }

    [Fact]
    public void ConflictIsAnsweredOnceWithTheFreshRevisionThenReported()
    {
        var save = new SubmissionAutosave();
        save.Loaded(5);
        save.Edited();
        save.Begin(1);
        Assert.True(save.RetryAfterConflict(freshRevision: 9));
        Assert.Equal(9, save.ExpectedRevision);
        Assert.False(save.RetryAfterConflict(10));      // the second conflict of the same attempt is real
        save.Conflicted("稿件已在别处修改。");
        Assert.Equal(AutosaveState.Conflict, save.State);
        Assert.True(save.IsProblem);
        Assert.Equal("稿件已在别处修改。", save.StatusText);
        Assert.False(save.NeedsSave);                   // no loop of requests; an edit or an explicit save starts again
        save.Edited();
        Assert.True(save.Begin(2));
        Assert.True(save.RetryAfterConflict(11));       // a new attempt may retry again
    }

    [Fact]
    public void ResetAndLoadedClearTheErrorAndTheRevision()
    {
        var save = new SubmissionAutosave();
        save.Loaded(2);
        save.Edited();
        save.Begin(1);
        save.Failed("x");
        save.Loaded(8);
        Assert.Equal(AutosaveState.Clean, save.State);
        Assert.Equal(string.Empty, save.Error);
        Assert.Equal(8, save.ExpectedRevision);
        save.Reset();
        Assert.Null(save.ExpectedRevision);
        Assert.False(save.NeedsSave);
    }
}
