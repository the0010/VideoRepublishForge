using System.Runtime.InteropServices.WindowsRuntime;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.Graphics.Imaging;
using Windows.Storage;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Decodes the background picture once at a bounded size and blurs it on a worker thread (three box passes, close to a Gaussian). The result
/// is an ordinary in-memory bitmap: nothing is blurred per frame, no file is written, and a fresh call replaces (and so releases) the old one.
/// The saved radius is in window pixels at about 1200 px wide; the decode is scaled down, so the radius is scaled with it.
/// </summary>
internal static class ImageBlur
{
    public static async Task<WriteableBitmap> LoadAsync(string path, int savedRadius)
    {
        var file = await StorageFile.GetFileFromPathAsync(System.IO.Path.GetFullPath(path));
        using var stream = await file.OpenReadAsync();
        var decoder = await BitmapDecoder.CreateAsync(stream);
        var (width, height) = PixelBlur.FitSize(decoder.OrientedPixelWidth, decoder.OrientedPixelHeight);
        var transform = new BitmapTransform { ScaledWidth = width, ScaledHeight = height, InterpolationMode = BitmapInterpolationMode.Fant };
        var data = await decoder.GetPixelDataAsync(BitmapPixelFormat.Bgra8, BitmapAlphaMode.Premultiplied, transform,
            ExifOrientationMode.RespectExifOrientation, ColorManagementMode.DoNotColorManage);
        var pixels = data.DetachPixelData();
        // The pixel count tells the real height of the buffer.
        var w = (int)width;
        var h = pixels.Length / 4 / Math.Max(1, w);
        var radius = PixelBlur.BoxRadius(savedRadius, w);
        if (radius > 0) await Task.Run(() => PixelBlur.Blur(pixels, w, h, radius));
        var bitmap = new WriteableBitmap(w, h);
        pixels.CopyTo(0, bitmap.PixelBuffer, 0u, pixels.Length);
        bitmap.Invalidate();
        return bitmap;
    }
}
