namespace VideoRepublishForge.Contracts;

/// <summary>
/// Deterministic synthetic subtitle data for the P1 editor prototype (plan 5.3).
/// The same (count, seed) always yields identical rows on every machine: it uses its own
/// xorshift generator instead of System.Random, whose sequence is not a stable contract.
/// No real configuration, media or user data is read.
///
/// Content categories (by display number, so every category is present from 1,000 rows on):
///   number % 11 == 4   empty translation
///   number % 13 == 6   two-line source and translation
///   number % 29 == 9   very long single line (source repeated four times)
///   number % 97 == 50  invalid time code (end equals or precedes start)
/// Everything else is a mixed Chinese/English line pair.
/// </summary>
public static class SyntheticSubtitleGenerator
{
    public const int DefaultSeed = 20261025;

    /// <summary>Upper bound that keeps start times inside the int millisecond range.</summary>
    public const int MaxCount = 200_000;

    /// <summary>The three capacities required by plan 5.3.</summary>
    public static readonly IReadOnlyList<int> SupportedCounts = new[] { 1_000, 10_000, 50_000 };

    private static readonly (string Source, string Translation)[] Pairs =
    {
        ("Welcome back to the channel, today we are talking about subtitles.", "欢迎回到频道，今天我们来聊聊字幕。"),
        ("First, open the 配置文件 and check the output path.", "首先，打开配置文件并检查输出路径。"),
        ("It takes about 10 minutes to process a 1080p video.", "处理一段 1080p 视频大约需要 10 分钟。"),
        ("今天我们来看看 GPU acceleration 到底有没有用。", "Today we look at whether GPU acceleration actually helps."),
        ("Don't forget to like, subscribe, and 打开小铃铛.", "别忘了点赞、订阅，并打开小铃铛。"),
        ("Section 3: error handling - what happens when the network drops?", "第 3 节：错误处理——网络中断时会发生什么？"),
        ("“Okay,” she said, “let's try it again.”", "“好吧，”她说，“我们再试一次。”"),
        ("The quick brown fox jumps over the lazy dog.", "敏捷的棕色狐狸跳过了懒狗。"),
    };

    public static IReadOnlyList<SubtitleRow> Generate(int count, int seed = DefaultSeed)
    {
        if (count < 1 || count > MaxCount)
        {
            throw new ArgumentOutOfRangeException(nameof(count), count, $"count must be between 1 and {MaxCount}.");
        }

        var state = Seed(seed);
        var rows = new SubtitleRow[count];
        var cursorMs = 0;

        for (var i = 0; i < count; i++)
        {
            var number = i + 1;
            var gap = 80 + (int)(Next(ref state) % 700u);
            var duration = 900 + (int)(Next(ref state) % 3600u);
            var pick = (int)(Next(ref state) % (uint)Pairs.Length);

            var startMs = cursorMs + gap;
            var endMs = startMs + duration;
            cursorMs = endMs;

            var source = Pairs[pick].Source;
            var translation = Pairs[pick].Translation;

            if (number % 13 == 6)
            {
                var next = Pairs[(pick + 1) % Pairs.Length];
                source = source + "\n" + next.Source;
                translation = translation + "\n" + next.Translation;
            }

            if (number % 29 == 9)
            {
                source = string.Join(" ", source, source, source, source);
                translation = string.Join(string.Empty, translation, translation, translation, translation);
            }

            if (number % 11 == 4)
            {
                translation = string.Empty;
            }

            if (number % 97 == 50)
            {
                // Invalid on purpose: alternate between zero length and negative length.
                endMs = number % 2 == 0 ? startMs : startMs - 150;
            }

            rows[i] = new SubtitleRow(number, number, startMs, endMs, source, translation);
        }

        return rows;
    }

    private static uint Seed(int seed)
    {
        var mixed = unchecked((uint)seed * 2654435761u);
        return mixed == 0 ? 0x9E3779B9u : mixed;
    }

    private static uint Next(ref uint state)
    {
        var x = state;
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        state = x;
        return x;
    }
}
