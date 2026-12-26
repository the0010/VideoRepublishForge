using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public sealed class PixelBlurTests
{
    [Fact]
    public void RadiusZeroLeavesPixelsAndTheBoxRadiusScalesWithWidth()
    {
        Assert.Equal(0, PixelBlur.BoxRadius(0, 1200));
        Assert.Equal(1, PixelBlur.BoxRadius(1, 100));
        Assert.True(PixelBlur.BoxRadius(24, 1600) > PixelBlur.BoxRadius(24, 800));
        var pixels = new byte[] { 0, 0, 0, 255, 255, 255, 255, 255 };
        var copy = (byte[])pixels.Clone();
        PixelBlur.Blur(pixels, 2, 1, 0);
        Assert.Equal(copy, pixels);
    }

    [Fact]
    public void BlurSpreadsABrightPixelAndKeepsAUniformImageUnchanged()
    {
        const int w = 9, h = 9;
        var uniform = Enumerable.Repeat((byte)120, w * h * 4).ToArray();
        PixelBlur.Blur(uniform, w, h, 2);
        Assert.All(uniform, value => Assert.InRange(value, 118, 120));

        var dot = new byte[w * h * 4];
        var centre = (4 * w + 4) * 4;
        for (var c = 0; c < 4; c++) dot[centre + c] = 255;
        PixelBlur.Blur(dot, w, h, 1);
        Assert.True(dot[centre] < 255 && dot[centre] > 0);
        Assert.True(dot[centre + 4] > 0 && dot[centre + w * 4] > 0);
    }

    [Fact]
    public void DecodeSizeIsBoundedAndNeverEnlarged()
    {
        Assert.Equal((800u, 600u), PixelBlur.FitSize(800, 600));
        var (width, height) = PixelBlur.FitSize(3200, 1600);
        Assert.Equal((uint)PixelBlur.MaxEdge, width);
        Assert.Equal((uint)PixelBlur.MaxEdge / 2, height);
    }
}
