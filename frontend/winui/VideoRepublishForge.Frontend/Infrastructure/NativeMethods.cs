using System.Runtime.InteropServices;

namespace VideoRepublishForge.Frontend.Infrastructure;

internal static class NativeMethods
{
    [DllImport("user32.dll")]
    internal static extern uint GetDpiForWindow(IntPtr hwnd);

    [DllImport("dwmapi.dll")]
    internal static extern int DwmSetWindowAttribute(IntPtr hwnd, int attribute, ref int value, int size);

    /// <summary>DWMWA_USE_IMMERSIVE_DARK_MODE (Windows 10 20H1 and later, Windows 11).</summary>
    internal const int DwmUseImmersiveDarkMode = 20;

    /// <summary>DWMWA_BORDER_COLOR, DWMWA_CAPTION_COLOR, DWMWA_TEXT_COLOR (Windows 11, build 22000 and later; value is a COLORREF).</summary>
    internal const int DwmBorderColor = 34;
    internal const int DwmCaptionColor = 35;
    internal const int DwmTextColor = 36;
}
