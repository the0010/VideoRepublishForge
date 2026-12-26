using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class EditingStateTests
{
    [Fact]
    public void FailedSaveCannotSwitchAndLatestSelectionWins()
    {
        var state = new SubmissionEditState();
        var first = state.Selected();
        Assert.False(state.CanSwitch(first, saved: false));
        var second = state.Selected();
        Assert.False(state.CanSwitch(first, saved: true));
        Assert.True(state.CanSwitch(second, saved: true));
    }

    [Fact]
    public void RefreshDuringSavePreservesPendingSelectionWithoutLoadingIt()
    {
        var state = new SubmissionEditState();
        var selection = state.Selected("b", "a");
        Assert.Equal("b", state.SelectionForRefresh("a"));
        Assert.False(state.AllowsBackgroundRefresh);
        Assert.True(state.CanSwitch(selection, saved: true));
        Assert.Equal("b", state.SelectionForRefresh("a"));
        state.FinishSelection(selection);
        Assert.Equal("b", state.SelectionForRefresh("b"));
        Assert.True(state.AllowsBackgroundRefresh);
    }

    [Fact]
    public void StaleSelectionCompletionCannotClearNewerIntent()
    {
        var state = new SubmissionEditState();
        var old = state.Selected("b", "a");
        var latest = state.Selected("c", "a");
        state.FinishSelection(old);
        Assert.Equal("c", state.SelectionForRefresh("a"));
        Assert.False(state.CanSwitch(old, saved: true));
        Assert.True(state.CanSwitch(latest, saved: true));
        state.FinishSelection(latest);
        Assert.Equal("a", state.SelectionForRefresh("a"));
    }

    [Fact]
    public async Task PendingSelectionSurvivesRefreshDuringDelayedSave()
    {
        var state = new SubmissionEditState();
        var selection = state.Selected("b", "a");
        var save = new TaskCompletionSource<bool>();
        Assert.Equal("b", state.SelectionForRefresh("a"));
        Assert.False(state.AllowsBackgroundRefresh);
        save.SetResult(true);
        Assert.True(state.CanSwitch(selection, await save.Task));
        Assert.False(state.AllowsBackgroundRefresh); // The explicit read has not completed yet.
        state.FinishSelection(selection);
        Assert.True(state.AllowsBackgroundRefresh);
    }

    [Fact]
    public void LateSaveAndRefreshCannotReplaceLaterInputOrAnotherEntry()
    {
        var state = new SubmissionEditState();
        state.Edited(); var version = state.EditVersion;
        Assert.True(state.CanApply("a", "a", version));
        state.Edited();
        Assert.False(state.CanApply("a", "a", version));
        Assert.False(state.CanApply("a", "b", state.EditVersion));
    }

    [Fact]
    public async Task DelayedSavePreservesNewInputAndAcceptsUnchangedDerivedFields()
    {
        var state = new SubmissionEditState();
        state.Edited();
        var version = state.EditVersion;
        var reply = new TaskCompletionSource<(string Title, string Description)>();
        var pending = reply.Task;
        state.Edited();
        reply.SetResult(("host title", "host derived description"));
        var host = await pending;
        Assert.False(state.CanApply("a", "a", version));
        Assert.Equal("later title", SubmissionEditState.MergeField("sent title", "later title", host.Title));
        Assert.Equal("host derived description", SubmissionEditState.MergeField("old description", "old description", host.Description));
        Assert.Equal("old title", SubmissionEditState.MergeField("sent title", "old title", host.Title));
    }
    [Fact]
    public void LateAcknowledgementKeepsNewTextAndOtherDocumentDrafts()
    {
        var drafts = new VersionedDrafts<(string, string)>();
        var a = ("a", "row"); var b = ("b", "row");
        drafts.Set(a, "submitted");
        var submitted = drafts.Version(a);
        drafts.Set(a, "new text");
        drafts.Set(b, "other document");
        Assert.False(drafts.Acknowledge(a, submitted));
        Assert.Equal("new text", drafts[a]);
        Assert.Equal("other document", drafts[b]);
        Assert.True(drafts.Acknowledge(a, drafts.Version(a)));
        Assert.False(drafts.ContainsKey(a));
        Assert.True(drafts.ContainsKey(b));
    }

    [Fact]
    public void RevertAndRetypeCannotReuseAnOldVersion()
    {
        var drafts = new VersionedDrafts<string>();
        drafts.Set("row", "first"); var old = drafts.Version("row");
        drafts.Remove("row"); drafts.Set("row", "first");
        Assert.False(drafts.Acknowledge("row", old));
        Assert.Equal("first", drafts["row"]);
    }

    [Fact]
    public void SavedMotionPreferenceAndRuntimeChangesAreObservable()
    {
        var preference = new MotionPreference();
        var observed = new List<bool>();
        preference.Changed += observed.Add;
        preference.Apply(true);
        Assert.True(preference.ReduceMotion);
        preference.Apply(true);
        preference.Apply(false);
        Assert.False(preference.ReduceMotion);
        Assert.Equal(new[] { true, false }, observed);
    }

    [Fact]
    public void EnablingReducedMotionInterruptsAnActiveDecorativeTransition()
    {
        var preference = new MotionPreference();
        var active = true;
        var opacity = 0.4;
        preference.BeginTransition(() => { active = false; opacity = 1; });
        preference.Apply(true);
        Assert.False(active);
        Assert.Equal(1.0, opacity);
        var finishes = 0;
        preference.BeginTransition(() => finishes++);
        Assert.Equal(1, finishes);
        preference.Apply(false);
        preference.BeginTransition(() => finishes++);
        preference.BeginTransition(() => finishes++);
        Assert.Equal(2, finishes);
        preference.FinishTransition();
        Assert.Equal(3, finishes);
    }
}
