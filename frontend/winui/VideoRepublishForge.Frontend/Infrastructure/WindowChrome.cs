using Microsoft.UI.Xaml;
using Windows.Graphics;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Helpers around the STANDARD window frame: DPI, logical client size, title bar theme sync.
/// Sizes follow plan section 6 P1 item 4: client area in logical units (DIPs), with the outer
/// frame and physical pixels reported separately so DPI comparisons are not distorted.
/// </summary>
internal static class WindowChrome
{
    public static IntPtr GetHandle(Window window) => WinRT.Interop.WindowNative.GetWindowHandle(window);

    public static uint GetDpi(Window window)
    {
        var dpi = NativeMethods.GetDpiForWindow(GetHandle(window));
        return dpi == 0 ? 96u : dpi;
    }

    public static double GetScale(Window window) => GetDpi(window) / 96.0;

    public static (double Width, double Height) GetClientLogicalSize(Window window)
    {
        var size = window.AppWindow.ClientSize;
        var scale = GetScale(window);
        return (size.Width / scale, size.Height / scale);
    }

    public static (int Width, int Height) GetClientPhysicalSize(Window window)
    {
        var size = window.AppWindow.ClientSize;
        return (size.Width, size.Height);
    }

    public static (int Width, int Height) GetOuterPhysicalSize(Window window)
    {
        var size = window.AppWindow.Size;
        return (size.Width, size.Height);
    }

    /// <summary>Smallest outer size (physical pixels) for the current DPI and frame: 800 x 620 logical client units.</summary>
    public static (int Width, int Height) MinOuterPhysicalSize(Window window)
    {
        var outer = window.AppWindow.Size;
        var client = window.AppWindow.ClientSize;
        return AppearanceMath.MinOuterSize(GetScale(window), outer.Width - client.Width, outer.Height - client.Height);
    }

    /// <summary>
    /// Keeps the window from being dragged below 800 x 620 logical units (same as the Qt window). The scaled value is
    /// set on the overlapped presenter; call again when the DPI changes (XamlRoot.Changed) because the physical
    /// minimum moves with the scale. Best effort: a presenter without the property just leaves the window free.
    /// </summary>
    public static void ApplyMinimumSize(Window window)
    {
        try
        {
            if (window.AppWindow.Presenter is not Microsoft.UI.Windowing.OverlappedPresenter presenter) return;
            var (width, height) = MinOuterPhysicalSize(window);
            if (presenter.PreferredMinimumWidth != width) presenter.PreferredMinimumWidth = width;
            if (presenter.PreferredMinimumHeight != height) presenter.PreferredMinimumHeight = height;
        }
        catch (Exception)
        {
            // Cosmetic guard only.
        }
    }

    /// <summary>Resizes the client area to a logical size. The window may still be clamped by the work area.</summary>
    public static void ResizeClientLogical(Window window, double logicalWidth, double logicalHeight)
    {
        var scale = GetScale(window);
        window.AppWindow.ResizeClient(new SizeInt32(
            (int)Math.Round(logicalWidth * scale),
            (int)Math.Round(logicalHeight * scale)));
    }

    /// <summary>
    /// Keeps the whole window (frame included) inside the current display's work area, centred.
    /// A fixed default size would otherwise run off small or scaled screens and hide the bottom
    /// controls behind the task bar.
    /// </summary>
    public static void FitToWorkArea(Window window)
    {
        try
        {
            var area = Microsoft.UI.Windowing.DisplayArea.GetFromWindowId(
                window.AppWindow.Id, Microsoft.UI.Windowing.DisplayAreaFallback.Nearest).WorkArea;
            var size = window.AppWindow.Size;
            var width = Math.Min(size.Width, area.Width);
            var height = Math.Min(size.Height, area.Height);
            if (width != size.Width || height != size.Height)
            {
                window.AppWindow.Resize(new SizeInt32(width, height));
            }

            window.AppWindow.Move(new PointInt32(
                area.X + (area.Width - width) / 2,
                area.Y + (area.Height - height) / 2));
        }
        catch (Exception)
        {
            // Placement is a convenience; the window stays where the system put it.
        }
    }

    /// <summary>
    /// Keeps the standard caption bar in step with the app theme (docs/ui-design-guide.md).
    /// Best effort: older Windows builds ignore the attribute.
    /// </summary>
    public static void ApplyTitleBarTheme(Window window, bool dark)
    {
        try
        {
            var value = dark ? 1 : 0;
            _ = NativeMethods.DwmSetWindowAttribute(
                GetHandle(window),
                NativeMethods.DwmUseImmersiveDarkMode,
                ref value,
                sizeof(int));
        }
        catch (Exception)
        {
            // Cosmetic only.
        }
    }

    /// <summary>
    /// Standard title bar in step with the page: immersive dark mode, and on Windows 11 (22000+) the caption, text and border colours
    /// (<see cref="AppearanceMath.TitleBar"/>; Qt gui/native_title_bar.py does the same). Lower builds skip the colours silently. Not
    /// The content is not extended into the title bar: the frame stays the system's. In high contrast the colours go back to the system default.
    /// </summary>
    public static void ApplyTitleBar(Window window, bool dark, bool acrylicActive, bool highContrast)
    {
        ApplyTitleBarTheme(window, dark && !highContrast);
        try
        {
            if (!AppearanceMath.SupportsTitleBarColors(Environment.OSVersion.Version.Build)) return;  // the manifest declares Windows 10/11
            var colors = AppearanceMath.TitleBar(dark, acrylicActive, highContrast);
            var handle = GetHandle(window);
            var caption = colors.Caption;
            var text = colors.Text;
            var border = colors.Border;
            _ = NativeMethods.DwmSetWindowAttribute(handle, NativeMethods.DwmCaptionColor, ref caption, sizeof(int));
            _ = NativeMethods.DwmSetWindowAttribute(handle, NativeMethods.DwmTextColor, ref text, sizeof(int));
            _ = NativeMethods.DwmSetWindowAttribute(handle, NativeMethods.DwmBorderColor, ref border, sizeof(int));
        }
        catch (Exception)
        {
            // Cosmetic only.
        }
    }

    public static bool IsHighContrast()
    {
        try
        {
            return new Windows.UI.ViewManagement.AccessibilitySettings().HighContrast;
        }
        catch (Exception)
        {
            return false;
        }
    }

    public static string Describe(Window window)
    {
        var (logicalWidth, logicalHeight) = GetClientLogicalSize(window);
        var (clientWidth, clientHeight) = GetClientPhysicalSize(window);
        var (outerWidth, outerHeight) = GetOuterPhysicalSize(window);
        var dpi = GetDpi(window);
        return $"客户区 {logicalWidth:F0} × {logicalHeight:F0}（逻辑单位）；"
            + $"物理像素 {clientWidth} × {clientHeight}（外框 {outerWidth} × {outerHeight}）；"
            + $"DPI {dpi}（缩放 {dpi / 96.0:P0}）；高对比度：{(IsHighContrast() ? "开启" : "关闭")}";
    }
}
