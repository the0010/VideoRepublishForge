using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class MotionDecorationTests
{
    [Fact]
    public void TurningReduceMotionOnFinishesEveryRunningDecorationOnce()
    {
        var motion = new MotionPreference();
        var finished = new List<string>();
        motion.RegisterDecoration(() => finished.Add("a"));
        motion.RegisterDecoration(() => finished.Add("b"));
        Assert.Equal(2, motion.RunningDecorations);
        motion.Apply(true);
        Assert.Equal(new[] { "a", "b" }, finished);
        Assert.Equal(0, motion.RunningDecorations);
        motion.Apply(false);
        motion.Apply(true);
        Assert.Equal(2, finished.Count);          // nothing finished twice
    }

    [Fact]
    public void ADecorationThatEndedByItselfIsNotFinishedAgain()
    {
        var motion = new MotionPreference();
        var count = 0;
        var unregister = motion.RegisterDecoration(() => count++);
        unregister();
        motion.Apply(true);
        Assert.Equal(0, count);
    }

    [Fact]
    public void DecorationsAreIndependentOfThePageTransition()
    {
        var motion = new MotionPreference();
        var pageTransitionEnded = 0;
        var decorationEnded = 0;
        motion.BeginTransition(() => pageTransitionEnded++);
        motion.RegisterDecoration(() => decorationEnded++);
        motion.BeginTransition(() => pageTransitionEnded++);    // a second page change ends the first transition only
        Assert.Equal(1, pageTransitionEnded);
        Assert.Equal(0, decorationEnded);
        motion.FinishTransition();
        Assert.Equal(2, pageTransitionEnded);
        Assert.Equal(0, decorationEnded);
        motion.FinishDecorations();
        Assert.Equal(1, decorationEnded);
    }
}
