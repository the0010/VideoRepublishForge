using System.Globalization;

namespace VideoRepublishForge.Contracts;

/// <summary>SRT style time codes: HH:MM:SS,mmm.</summary>
public static class TimeCode
{
    public static string Format(int milliseconds)
    {
        var ms = Math.Max(0, milliseconds);
        var hours = ms / 3_600_000;
        var minutes = ms / 60_000 % 60;
        var seconds = ms / 1_000 % 60;
        var fraction = ms % 1_000;
        return FormattableString.Invariant($"{hours:D2}:{minutes:D2}:{seconds:D2},{fraction:D3}");
    }

    /// <summary>Parses HH:MM:SS,mmm (a '.' separator is accepted). Returns false for anything else.</summary>
    public static bool TryParse(string? text, out int milliseconds)
    {
        milliseconds = 0;
        if (string.IsNullOrWhiteSpace(text))
        {
            return false;
        }

        var normalized = text.Trim().Replace('.', ',');
        var comma = normalized.IndexOf(',');
        if (comma < 0)
        {
            return false;
        }

        var parts = normalized.Substring(0, comma).Split(':');
        var fractionText = normalized.Substring(comma + 1);
        if (parts.Length != 3 || fractionText.Length != 3)
        {
            return false;
        }

        const NumberStyles digits = NumberStyles.None;
        var culture = CultureInfo.InvariantCulture;
        if (!int.TryParse(parts[0], digits, culture, out var hours)
            || !int.TryParse(parts[1], digits, culture, out var minutes)
            || !int.TryParse(parts[2], digits, culture, out var seconds)
            || !int.TryParse(fractionText, digits, culture, out var fraction))
        {
            return false;
        }

        if (minutes > 59 || seconds > 59)
        {
            return false;
        }

        var total = (((hours * 60L) + minutes) * 60L + seconds) * 1000L + fraction;
        if (total > int.MaxValue)
        {
            return false;
        }

        milliseconds = (int)total;
        return true;
    }
}
