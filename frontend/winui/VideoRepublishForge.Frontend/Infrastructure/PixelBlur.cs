namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>The pure parts of the background blur (sizes and the box passes), separate from the Windows imaging calls so they can be tested.</summary>
internal static class PixelBlur
{
    public const int MaxEdge = 1600;
    private const double ReferenceWidth = 1200;

    /// <summary>The box radius in decoded pixels for a saved radius (0 means no blur).</summary>
    public static int BoxRadius(int savedRadius, int decodedWidth) =>
        savedRadius <= 0 ? 0 : Math.Max(1, (int)Math.Round(savedRadius * decodedWidth / ReferenceWidth * 0.55));

    /// <summary>The decoded size: the longest edge at most <see cref="MaxEdge"/>, never enlarged.</summary>
    public static (uint Width, uint Height) FitSize(uint width, uint height)
    {
        var longest = Math.Max(width, height);
        if (longest <= MaxEdge || longest == 0) return (width, height);
        var scale = (double)MaxEdge / longest;
        return ((uint)Math.Max(1, Math.Round(width * scale)), (uint)Math.Max(1, Math.Round(height * scale)));
    }

    /// <summary>Three horizontal and vertical box passes over BGRA bytes (premultiplied, so every channel is blurred alike).</summary>
    public static void Blur(byte[] pixels, int width, int height, int radius)
    {
        if (radius <= 0 || width <= 0 || height <= 0) return;
        var line = new byte[Math.Max(width, height) * 4];
        for (var pass = 0; pass < 3; pass++)
        {
            for (var y = 0; y < height; y++) BoxLine(pixels, y * width * 4, 4, width, radius, line);
            for (var x = 0; x < width; x++) BoxLine(pixels, x * 4, width * 4, height, radius, line);
        }
    }

    /// <summary>One box pass along a line of <paramref name="count"/> pixels (edges clamp to the border pixel).</summary>
    private static void BoxLine(byte[] pixels, int start, int stride, int count, int radius, byte[] line)
    {
        var window = 2 * radius + 1;
        for (var c = 0; c < 4; c++)
        {
            long sum = 0;
            for (var i = -radius; i <= radius; i++) sum += pixels[start + Math.Clamp(i, 0, count - 1) * stride + c];
            for (var i = 0; i < count; i++)
            {
                line[i * 4 + c] = (byte)(sum / window);
                sum += pixels[start + Math.Min(i + radius + 1, count - 1) * stride + c];
                sum -= pixels[start + Math.Max(i - radius, 0) * stride + c];
            }
        }
        for (var i = 0; i < count; i++)
            for (var c = 0; c < 4; c++) pixels[start + i * stride + c] = line[i * 4 + c];
    }
}
