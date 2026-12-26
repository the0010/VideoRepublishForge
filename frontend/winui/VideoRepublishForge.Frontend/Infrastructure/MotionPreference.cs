namespace VideoRepublishForge.Frontend.Infrastructure;

internal sealed class MotionPreference
{
    public bool ReduceMotion { get; private set; }
    public event Action<bool>? Changed;
    private Action? _finishTransition;
    private readonly List<Action> _decorations = new();

    public void BeginTransition(Action finish)
    {
        FinishTransition();
        if (ReduceMotion) { finish(); return; }
        _finishTransition = finish;
    }
    public void FinishTransition()
    {
        var finish = _finishTransition;
        _finishTransition = null;
        finish?.Invoke();
    }

    /// <summary>
    /// Registers a running decorative animation that is NOT the page transition (for example a height transition of a collapsing section),
    /// so any number of them may run at once and none of them ends the page transition. Turning "reduce motion" on calls every
    /// registered <paramref name="finish"/> once; the returned action unregisters it (call it when the animation ends by itself).
    /// </summary>
    public Action RegisterDecoration(Action finish)
    {
        _decorations.Add(finish);
        return () => _decorations.Remove(finish);
    }

    /// <summary>Ends every registered decorative animation immediately (each one is unregistered first, then finished).</summary>
    public void FinishDecorations()
    {
        var running = _decorations.ToArray();
        _decorations.Clear();
        foreach (var finish in running) finish();
    }

    public int RunningDecorations => _decorations.Count;

    public void Apply(bool value)
    {
        if (ReduceMotion == value) return;
        ReduceMotion = value;
        if (value) { FinishTransition(); FinishDecorations(); }
        Changed?.Invoke(value);
    }
}
