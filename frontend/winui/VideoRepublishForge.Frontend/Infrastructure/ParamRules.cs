namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>One condition of a parameter that depends on another value: <see cref="Key"/> must currently have the text <see cref="Expected"/>.</summary>
public readonly record struct ParamCondition(string Key, string Expected);

/// <summary>
/// The rules of the speech parameter form as plain functions, without any WinUI or JSON type (the tests project links this file as it is).
/// The host publishes the rules in its parameter table (<c>depends_on</c>, <c>max_ref</c>, <c>zero_label</c>, <c>unit</c>) and validates every
/// value on save; these functions only decide what the form shows (disabled, limited, labelled) before that. A table without the new fields
/// (an older host) gives no condition, no limit and no label, which is the earlier behaviour: everything enabled, the declared range.
/// </summary>
public static class ParamRules
{
    /// <summary>The text form of a boolean in a condition ("true" / "false"), so one comparison covers switches, drop-downs and text.</summary>
    public static string Text(bool value) => value ? "true" : "false";

    /// <summary>
    /// Whether every condition holds. <paramref name="valueOf"/> answers the current text of a key, or null when the form does not know it;
    /// an unknown key never disables a field (a missing value must not lock the user out of a setting).
    /// </summary>
    public static bool Holds(IReadOnlyList<ParamCondition> conditions, Func<string, string?> valueOf)
    {
        foreach (var condition in conditions)
        {
            var current = valueOf(condition.Key);
            if (current is null) continue;
            if (!string.Equals(current, condition.Expected, StringComparison.OrdinalIgnoreCase)) return false;
        }
        return true;
    }

    /// <summary>The upper limit of a number: the declared maximum, lowered to the value of the entry it is bound to (Qt: target seconds at most the maximum seconds).</summary>
    public static double EffectiveMax(double declaredMax, double? referenceValue) =>
        referenceValue is double reference && !double.IsNaN(reference) && reference < declaredMax ? reference : declaredMax;

    /// <summary>The value to show after the limit dropped below it (a value above the new limit is brought down, never up).</summary>
    public static double Clamp(double value, double minimum, double maximum) =>
        double.IsNaN(value) ? value : Math.Max(minimum, Math.Min(maximum, value));

    /// <summary>The word that explains the value 0 ("官方默认（32）"), or an empty text when the value is not 0 or the host gave none.</summary>
    public static string ZeroNote(double value, string? zeroLabel) =>
        !string.IsNullOrEmpty(zeroLabel) && !double.IsNaN(value) && value == 0 ? zeroLabel! : string.Empty;

    /// <summary>The label with its unit for a screen reader ("最短语音段（毫秒）"); the form shows the unit as its own small text.</summary>
    public static string NameWithUnit(string label, string? unit) => string.IsNullOrEmpty(unit) ? label : $"{label}（{unit}）";

    /// <summary>
    /// Coming back to the page: the host's parameters replace what is shown only when nothing was edited and nothing runs. An unsaved edit is
    /// kept (and said so); while a run is active the page shows the frozen values it already has.
    /// </summary>
    public static bool ShouldReload(bool hasUnsavedEdits, bool running) => !hasUnsavedEdits && !running;

    /// <summary>"有 3 项未保存的更改" / "所有更改已保存".</summary>
    public static string UnsavedText(int count) => count > 0 ? $"有 {count} 项未保存的更改" : "所有更改已保存";
}
