namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>An appearance scheme the host reports (the same table as the Qt settings page).</summary>
internal sealed record AppearancePreset(string Key, string Title, string Description, int BackgroundOpacity, int SurfaceOpacity, int BlurRadius);

/// <summary>
/// Pure appearance and window-placement arithmetic with no WinUI types, so the unit tests can compile it.
/// Nothing here reads settings or touches a window.
/// </summary>
internal static class AppearanceMath
{
    public const string DefaultAccent = "#f16b52";

    /// <summary>Smallest client area in logical (DIP) units; same as the Qt window (gui/main_window.py _MIN_WINDOW_SIZE).</summary>
    public const int MinClientWidth = 800;
    public const int MinClientHeight = 620;

    /// <summary>
    /// Smallest OUTER window size in physical pixels at <paramref name="scale"/> (DPI / 96): the logical client minimum
    /// scaled, plus the non-client frame (outer minus client, already physical).
    /// </summary>
    public static (int Width, int Height) MinOuterSize(double scale, int frameWidth, int frameHeight) =>
        ((int)Math.Round(MinClientWidth * scale) + Math.Max(0, frameWidth), (int)Math.Round(MinClientHeight * scale) + Math.Max(0, frameHeight));

    /// <summary>Parses a strict #RGB / #RRGGBB colour, the only forms the host stores.</summary>
    public static bool TryParseHex(string? text, out (byte R, byte G, byte B) rgb)
    {
        rgb = default;
        if (string.IsNullOrEmpty(text) || text[0] != '#' || (text.Length != 7 && text.Length != 4)) return false;
        var digits = text.Substring(1);
        if (digits.Length == 3) digits = string.Concat(digits.Select(c => $"{c}{c}"));
        if (!digits.All(Uri.IsHexDigit)) return false;
        rgb = (Convert.ToByte(digits.Substring(0, 2), 16), Convert.ToByte(digits.Substring(2, 2), 16), Convert.ToByte(digits.Substring(4, 2), 16));
        return true;
    }

    public static string ToHex((byte R, byte G, byte B) rgb) => $"#{rgb.R:x2}{rgb.G:x2}{rgb.B:x2}";

    /// <summary>WCAG relative luminance in 0..1.</summary>
    public static double Luminance((byte R, byte G, byte B) rgb)
    {
        static double Channel(byte value)
        {
            var c = value / 255.0;
            return c <= 0.03928 ? c / 12.92 : Math.Pow((c + 0.055) / 1.055, 2.4);
        }
        return 0.2126 * Channel(rgb.R) + 0.7152 * Channel(rgb.G) + 0.0722 * Channel(rgb.B);
    }

    /// <summary>True when text on this accent should be dark (the contrast against black beats white).</summary>
    public static bool PrefersDarkTextOn((byte R, byte G, byte B) accent)
    {
        var luminance = Luminance(accent);
        return (luminance + 0.05) / 0.05 > 1.05 / (luminance + 0.05);
    }

    /// <summary>WCAG contrast ratio, 1..21.</summary>
    public static double ContrastRatio((byte R, byte G, byte B) first, (byte R, byte G, byte B) second)
    {
        var a = Luminance(first);
        var b = Luminance(second);
        return (Math.Max(a, b) + 0.05) / (Math.Min(a, b) + 0.05);
    }

    private static readonly (byte R, byte G, byte B) White = (255, 255, 255);
    private static readonly (byte R, byte G, byte B) NearBlack = (0x17, 0x19, 0x1b);
    private static readonly (byte R, byte G, byte B) Black = (0, 0, 0);

    /// <summary>
    /// The text colour on an accent fill, same rule as the Qt front end (gui/design_tokens.py _on_accent): white when it reaches 4.5:1,
    /// otherwise the near black #17191b when that does, otherwise pure black.
    /// </summary>
    public static (byte R, byte G, byte B) OnAccent((byte R, byte G, byte B) accent)
    {
        if (ContrastRatio(White, accent) >= 4.5) return White;
        if (ContrastRatio(NearBlack, accent) >= 4.5) return NearBlack;
        return Black;
    }

    /// <summary>Linear mix of two colours, <paramref name="amount"/> 0 = first, 1 = second (Qt _mix).</summary>
    public static (byte R, byte G, byte B) Mix((byte R, byte G, byte B) first, (byte R, byte G, byte B) second, double amount)
    {
        static byte Channel(byte a, byte b, double t) => (byte)Math.Clamp((int)Math.Round(a + (b - a) * t), 0, 255);
        return (Channel(first.R, second.R, amount), Channel(first.G, second.G, amount), Channel(first.B, second.B, amount));
    }

    public static readonly (byte R, byte G, byte B) LightSurface = (0xff, 0xfe, 0xfa);
    public static readonly (byte R, byte G, byte B) DarkSurface = (0x24, 0x26, 0x28);

    /// <summary>The soft accent fill: the surface mixed with 9 % (light) or 12 % (dark) of the accent (Qt _accented_colors).</summary>
    public static (byte R, byte G, byte B) AccentSoft((byte R, byte G, byte B) accent, bool dark) =>
        Mix(dark ? DarkSurface : LightSurface, accent, dark ? 0.12 : 0.09);

    /// <summary>True for a light system background colour (the usual 5G + 2R + B test used for UISettings colours).</summary>
    public static bool IsLightColor(byte r, byte g, byte b) => 5 * g + 2 * r + b > 8 * 128;

    /// <summary>The opacities Appearance applies, as fractions 0..1. Without an active material everything is opaque.</summary>
    public readonly record struct Opacities(double Scrim, double Surface, double Control, double AccentFill, double Popup);

    public static Opacities EffectiveOpacities(bool materialActive, int background, int surface, int control, int popup)
    {
        static double Fraction(int percent) => Math.Clamp(percent, 0, 100) / 100.0;
        if (!materialActive) return new Opacities(1, 1, 1, 1, 1);
        var controlFraction = Fraction(control);
        return new Opacities(Fraction(background), Fraction(surface), controlFraction, TokenGroups.AccentFillOpacity(controlFraction), Fraction(popup));
    }

    /// <summary>DwmSetWindowAttribute value meaning "system default colour" (DWMWA_COLOR_DEFAULT).</summary>
    public const int DwmColorDefault = unchecked((int)0xFFFFFFFF);

    /// <summary>A COLORREF (0x00BBGGRR) for an RGB colour, the format of the DWM caption, text and border colour attributes.</summary>
    public static int ToColorRef((byte R, byte G, byte B) rgb) => rgb.B << 16 | rgb.G << 8 | rgb.R;

    public static readonly (byte R, byte G, byte B) LightBackground = (0xf3, 0xf2, 0xee);
    public static readonly (byte R, byte G, byte B) DarkBackground = (0x1b, 0x1c, 0x1e);
    public static readonly (byte R, byte G, byte B) LightText = (0x20, 0x23, 0x23);
    public static readonly (byte R, byte G, byte B) DarkText = (0xec, 0xec, 0xe7);

    /// <summary>The caption, text and border colours the standard title bar gets (the page tokens, as in Qt native_title_bar.py).</summary>
    public readonly record struct TitleBarColors(int Caption, int Text, int Border);

    /// <summary>
    /// Light/dark page background and text colours for the title bar. When the system draws the material (Acrylic) or in high contrast
    /// the caption stays the system default so the frame matches what is behind it; text and border follow the tokens except in high
    /// contrast, where everything is the system's.
    /// </summary>
    public static TitleBarColors TitleBar(bool dark, bool acrylicActive, bool highContrast)
    {
        if (highContrast) return new TitleBarColors(DwmColorDefault, DwmColorDefault, DwmColorDefault);
        var background = ToColorRef(dark ? DarkBackground : LightBackground);
        var text = ToColorRef(dark ? DarkText : LightText);
        return new TitleBarColors(acrylicActive ? DwmColorDefault : background, text, background);
    }

    /// <summary>The DWM caption / text / border colour attributes exist from Windows 11 (build 22000); earlier builds skip them silently.</summary>
    public static bool SupportsTitleBarColors(int osBuild) => osBuild >= 22000;

    /// <summary>Multiplies the alpha of an ARGB colour (used to derive the hover/pressed accent tones).</summary>
    public static byte ScaleAlpha(double fraction) => (byte)Math.Round(Math.Clamp(fraction, 0, 1) * 255);

    /// <summary>
    /// Which scheme the current values amount to: "focus" when the background effect is off, a preset when
    /// every value matches it (and the control opacity is untouched), otherwise "custom". Same rule as Qt.
    /// </summary>
    public static string DetectScheme(bool enabled, int backgroundOpacity, int surfaceOpacity, int controlOpacity,
        int blurRadius, bool imageActive, IEnumerable<AppearancePreset> presets)
    {
        if (!enabled) return "focus";
        if (controlOpacity == 100)
            foreach (var preset in presets)
                if (backgroundOpacity == preset.BackgroundOpacity && surfaceOpacity == preset.SurfaceOpacity
                    && blurRadius == preset.BlurRadius && (preset.Key != "image" || imageActive))
                    return preset.Key;
        return "custom";
    }

    /// <summary>
    /// Fits a saved window rectangle onto the given work areas: null when it is off every screen or larger than
    /// all of them (the caller then keeps its default placement), otherwise the rectangle unchanged.
    /// </summary>
    public static (int X, int Y, int Width, int Height)? FitSavedWindow(
        int x, int y, int width, int height, IReadOnlyList<(int X, int Y, int Width, int Height)> workAreas,
        int minWidth = 320, int minHeight = 320)
    {
        if (width < minWidth || height < minHeight || workAreas.Count == 0) return null;
        if (width > workAreas.Max(a => a.Width) || height > workAreas.Max(a => a.Height)) return null;
        foreach (var area in workAreas)
        {
            var overlapWidth = Math.Min(x + width, area.X + area.Width) - Math.Max(x, area.X);
            var overlapHeight = Math.Min(y + height, area.Y + area.Height) - Math.Max(y, area.Y);
            // At least a draggable strip of the title bar must be visible.
            if (overlapWidth >= 120 && overlapHeight >= 40) return (x, y, width, height);
        }
        return null;
    }

    /// <summary>System materials tried in order for a background mode; the image modes ("legacy", "image") fall back to Acrylic only.</summary>
    public static string[] MaterialOrder(string mode) => mode switch
    {
        "mica" => new[] { "mica", "acrylic" },
        _ => new[] { "acrylic" },
    };

    /// <summary>
    /// The quick toggle: dark Mica, dark Acrylic, light Mica, light Acrylic, then dark Mica again. Any other theme/mode (follow system,
    /// image, legacy) enters at dark Mica. A material the system lacks is skipped; with neither, dark and light alternate.
    /// </summary>
    public static (string Theme, string Mode) NextQuickState(string theme, string mode, bool micaSupported, bool acrylicSupported)
    {
        var cycle = new List<(string Theme, string Mode)>();
        foreach (var t in new[] { "dark", "light" })
            foreach (var m in new[] { "mica", "acrylic" })
                if (m == "mica" ? micaSupported : acrylicSupported) cycle.Add((t, m));
        if (cycle.Count == 0) cycle.AddRange(new[] { ("dark", "mica"), ("light", "mica") });
        var index = cycle.IndexOf((theme, mode));
        return cycle[(index + 1) % cycle.Count];
    }

    /// <summary>Describes what the saved background settings amount to on screen (the saved-value to effect mapping).</summary>
    public static string DescribeBackground(bool enabled, string imagePath, bool imageLoaded, bool acrylicActive, bool acrylicSupported,
        bool imagePending = false, bool highContrast = false, bool transparencyOff = false)
    {
        if (!enabled) return "背景效果已关闭，使用纯色背景；已选图片与细调值保留。";
        if (highContrast) return "高对比度已开启：使用系统配色，不显示背景图片和 Acrylic；已选图片与细调值保留。";
        if (imagePending) return "正在读取背景图片；成功后应用，无法解码时回退到 Acrylic 或纯色背景。";
        if (imageLoaded) return "图片背景已生效：图片铺满窗口，背景遮罩与各层不透明度已应用；图片毛玻璃按保存的半径处理（0 为关闭）。";
        var fallback = string.IsNullOrEmpty(imagePath) ? string.Empty : "所选图片缺失或无法读取，已回退；";
        if (acrylicActive) return fallback + "已启用系统 Acrylic 背景（系统自带模糊，图片毛玻璃半径不适用；实际材质受系统透明效果、节能和远程会话影响）。";
        if (transparencyOff && acrylicSupported)
            return fallback + "系统的“透明效果”已关闭，Acrylic 不可用，已回退到纯色背景；在 Windows 设置的“个性化 › 颜色”中打开“透明效果”后生效。";
        return fallback + (acrylicSupported ? "Acrylic 未能启用，已回退到纯色背景。" : "本机不支持 Acrylic，已回退到纯色背景。");
    }
}
