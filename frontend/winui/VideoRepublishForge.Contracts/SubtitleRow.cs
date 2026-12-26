namespace VideoRepublishForge.Contracts;

/// <summary>
/// One subtitle row as exchanged between the document owner and the UI.
/// Times are integer milliseconds (plan 4.2: never floating seconds as the edit authority).
/// <see cref="Id"/> is the stable row identity; <see cref="Number"/> is only the display number.
/// </summary>
public sealed record SubtitleRow(
    long Id,
    int Number,
    int StartMs,
    int EndMs,
    string Source,
    string Translation)
{
    /// <summary>A time code is valid when it starts at or after zero and ends strictly after it starts.</summary>
    public bool HasValidTimeCode => StartMs >= 0 && EndMs > StartMs;
}
