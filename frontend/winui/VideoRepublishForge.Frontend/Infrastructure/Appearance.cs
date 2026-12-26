using System.Text.Json;
using Microsoft.UI;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Imaging;
using VideoRepublishForge.Contracts;
using Windows.UI;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Applies the saved appearance preferences (accent colour, bold text, background image / Acrylic, layer opacities)
/// to the running window by changing the Palette brushes IN PLACE (Themes/Palette.xaml, found through <see cref="TokenRegistry"/>).
/// Native controls reach those brushes through Themes/ControlMap.xaml, so every existing control updates at once and this class
/// never edits a native control resource. The host owns the values; this class only maps "saved value" to "effect on screen" and
/// reports the effective state. Which brush receives which opacity is <see cref="TokenGroups"/>: only fills, never text, icons,
/// lines or selection marks. Window blur is not applied (no Win2D dependency): the blur radii are saved unchanged and the status
/// line says so. The system can override the preferences: high contrast turns the image and Acrylic off, and a system with
/// "transparency effects" switched off gets no Acrylic; both are reported in <see cref="Status"/> and re-evaluated when the system
/// changes (<see cref="OnSystemChanged"/>).
/// </summary>
internal static class Appearance
{
    /// <summary>The effective background state, for the settings page.</summary>
    public static string Status { get; private set; } = "使用纯色背景。";
    public static event Action? Changed;
    private static JsonElement _saved;
    private static JsonElement _current;
    private static object? _image;   // a BitmapImage (no blur) or a blurred WriteableBitmap
    private static int _imageRadius;
    private static DateTime _imageStamp;
    private static bool _blurPending;
    private static int _generation;
    private static string _imagePath = string.Empty;
    private static bool _imageReady;
    private static bool _imageFailed;
    public static JsonElement SavedSettings => _saved.ValueKind == JsonValueKind.Object ? _saved.Clone() : default;

    /// <summary>Translation preview preferences (W05): visible text lines per cell and the font size in px.</summary>
    public static int PreviewLines { get; private set; } = 3;
    public static double PreviewFontSize { get; private set; } = 13;

    private static void ForBrush(string key, Action<SolidColorBrush> change) => TokenRegistry.Each(key, change);

    private static Color ToColor((byte R, byte G, byte B) rgb, byte alpha = 255) => Color.FromArgb(alpha, rgb.R, rgb.G, rgb.B);

    /// <summary>Applies every appearance value found in <paramref name="settings"/> (the host's settings view).</summary>
    public static void Apply(MainWindow window, JsonElement settings)
    {
        _saved = settings.Clone();
        // A save keeps the decoded (and blurred) image; a failed decode is retried, and so is a file that changed on disk.
        var path = settings.Str("window_background_image_path");
        if (_imageFailed || FileStamp(path) != _imageStamp) ResetImage();
        ApplyValues(window, settings);
    }

    /// <summary>The "reload" button: read the picture again, even if nothing seems to have changed.</summary>
    public static void Reload(MainWindow window)
    {
        ResetImage();
        if (_current.ValueKind == JsonValueKind.Object) ApplyValues(window, _current);
    }

    private static void ResetImage()
    {
        _image = null;
        _imageReady = false;
        _imageFailed = false;
        _blurPending = false;
        _generation++;
    }

    private static DateTime FileStamp(string path)
    {
        try { return path.Length > 0 && System.IO.File.Exists(path) ? System.IO.File.GetLastWriteTimeUtc(path) : default; }
        catch (Exception) { return default; }
    }

    /// <summary>Window-only draft preview. It never updates the host or the saved baseline.</summary>
    public static void Preview(MainWindow window, JsonElement settings) => ApplyValues(window, settings);

    public static void RestoreSaved(MainWindow window)
    {
        if (_saved.ValueKind == JsonValueKind.Object) ApplyValues(window, _saved);
    }

    /// <summary>The system theme, "transparency effects" switch or high contrast changed: evaluate the current values again.</summary>
    public static void OnSystemChanged(MainWindow window)
    {
        if (_current.ValueKind == JsonValueKind.Object) ApplyValues(window, _current);
    }

    private static void ApplyValues(MainWindow window, JsonElement settings)
    {
        if (window.IsClosed) return;
        _current = settings.Clone();
        var theme = settings.Str("theme");
        window.ApplyTheme(theme switch { "dark" => ElementTheme.Dark, "auto" => ElementTheme.Default, _ => ElementTheme.Light });
        PrototypeSettings.ReduceMotion = settings.Bool("reduce_motion");
        ApplyAccent(settings.Str("accent_color", AppearanceMath.DefaultAccent));
        window.ApplyFontBold(settings.Bool("font_bold"));
        PreviewLines = (int)Math.Clamp(settings.Int("preview_visible_lines", 3), 2, 5);
        PreviewFontSize = Math.Clamp(settings.Int("preview_font_size", 13), 9, 24);
        ApplyBackground(window, settings);
        Changed?.Invoke();
    }

    /// <summary>
    /// Re-colours the accent family. Palette brushes first (ControlMap aliases them onto the native keys); the library's own copies of
    /// the accent keys are updated too because templates that were not mapped resolve their aliases inside XamlControlsResources.
    /// Opaque marks (VrfAccentBrush, hover/pressed tones, on-accent text) never get an Opacity; the accent button fill is in
    /// <see cref="TokenGroups.AccentFill"/>.
    /// </summary>
    private static void ApplyAccent(string hex)
    {
        if (!AppearanceMath.TryParseHex(hex, out var rgb)) AppearanceMath.TryParseHex(AppearanceMath.DefaultAccent, out rgb);
        var hover = AppearanceMath.ScaleAlpha(0.9);
        var pressed = AppearanceMath.ScaleAlpha(0.8);
        var onAccent = ToColor(AppearanceMath.OnAccent(rgb));

        ForBrush("VrfAccentBrush", b => b.Color = ToColor(rgb));
        ForBrush("VrfAccentHoverBrush", b => b.Color = ToColor(rgb, hover));
        ForBrush("VrfAccentPressedBrush", b => b.Color = ToColor(rgb, pressed));
        ForBrush("VrfAccentFillBrush", b => b.Color = ToColor(rgb));
        ForBrush("VrfAccentFillHoverBrush", b => b.Color = ToColor(rgb, hover));
        ForBrush("VrfAccentFillPressedBrush", b => b.Color = ToColor(rgb, pressed));
        ForBrush("VrfOnAccentBrush", b => b.Color = onAccent);
        // The soft fill differs per theme: it is the theme's surface mixed with the accent.
        if (TokenRegistry.Get("VrfAccentSoftBrush", "Light") is { } lightSoft) lightSoft.Color = ToColor(AppearanceMath.AccentSoft(rgb, dark: false));
        if (TokenRegistry.Get("VrfAccentSoftBrush", "Dark") is { } darkSoft) darkSoft.Color = ToColor(AppearanceMath.AccentSoft(rgb, dark: true));

        foreach (var brush in TokenRegistry.LibraryBrushes("AccentFillColorDefaultBrush")) brush.Color = ToColor(rgb);
        foreach (var brush in TokenRegistry.LibraryBrushes("AccentFillColorSecondaryBrush")) brush.Color = ToColor(rgb, hover);
        foreach (var brush in TokenRegistry.LibraryBrushes("AccentFillColorTertiaryBrush")) brush.Color = ToColor(rgb, pressed);
        foreach (var brush in TokenRegistry.LibraryBrushes("TextOnAccentFillColorPrimaryBrush")) brush.Color = onAccent;
        foreach (var brush in TokenRegistry.LibraryBrushes("TextOnAccentFillColorSecondaryBrush")) brush.Color = onAccent;
        foreach (var brush in TokenRegistry.LibraryBrushes("AccentTextFillColorPrimaryBrush")) brush.Color = ToColor(rgb);
        foreach (var brush in TokenRegistry.LibraryBrushes("AccentTextFillColorSecondaryBrush")) brush.Color = ToColor(rgb, hover);
        foreach (var brush in TokenRegistry.LibraryBrushes("AccentTextFillColorTertiaryBrush")) brush.Color = ToColor(rgb, pressed);
    }

    private static void ApplyBackground(MainWindow window, JsonElement s)
    {
        if (window.IsClosed) return;
        var enabled = s.Bool("window_background_enabled");
        var path = s.Str("window_background_image_path");
        var highContrast = SystemAppearance.HighContrast;
        var transparencyOn = SystemAppearance.TransparencyEnabled;

        var blurRadius = (int)Math.Clamp(s.Int("window_background_blur_radius", 24), 0, 64);
        if (path != _imagePath || blurRadius != _imageRadius)
        {
            _imagePath = path;
            _imageRadius = blurRadius;
            ResetImage();
        }
        // High contrast shows neither the picture nor Acrylic: the system colours are the whole background.
        // "mica" / "acrylic" modes keep the saved picture and its tuning but do not show it.
        var mode = s.Str("winui_background_mode", "legacy");
        var fileAvailable = enabled && !highContrast && path.Length > 0 && System.IO.File.Exists(path) && mode is "legacy" or "image";
        if (fileAvailable && _image is null && !_imageFailed && !_blurPending)
        {
            _imageStamp = FileStamp(path);
            if (blurRadius > 0) LoadBlurred(window, path, blurRadius);
            else LoadPlain(window, path);
        }
        var imageLoaded = fileAvailable && _imageReady && !_imageFailed;
        var imagePending = fileAvailable && !_imageReady && !_imageFailed;
        window.SetBackgroundImage(imageLoaded || imagePending ? _image : null);

        // Acrylic needs the system "transparency effects"; without them the system would paint a flat fallback anyway, so the
        // plain theme colour is used and the status line says why.
        var acrylicSupported = window.AcrylicSupported;
        var materialActive = false;
        var micaActive = false;
        if (enabled && !highContrast && !imageLoaded && transparencyOn)
        {
            foreach (var kind in AppearanceMath.MaterialOrder(mode))
            {
                if (kind == "mica" ? !window.MicaSupported : !window.AcrylicSupported) continue;
                if (!window.SetMaterial(kind)) continue;
                materialActive = true;
                micaActive = kind == "mica";
                break;
            }
        }
        if (!materialActive) window.SetMaterial(string.Empty);
        var acrylicActive = materialActive && !micaActive;
        var active = imageLoaded || materialActive;

        // The page area is always transparent (every Page root and the navigation content background are Transparent): the
        // BackgroundScrim is the only layer that covers the material, and the fills on top carry their own group opacity.
        var opacities = AppearanceMath.EffectiveOpacities(active,
            (int)s.Int("window_background_opacity", 50), (int)s.Int("window_surface_opacity", 70),
            (int)s.Int("window_control_opacity", 70), (int)s.Int("window_popup_opacity", 85));
        window.SetBackgroundScrim(opacities.Scrim);
        TokenRegistry.SetOpacity(TokenGroups.Surface, opacities.Surface);
        TokenRegistry.SetOpacity(TokenGroups.Control, opacities.Control);
        TokenRegistry.SetOpacity(TokenGroups.AccentFill, opacities.AccentFill);
        TokenRegistry.SetOpacity(TokenGroups.Popup, opacities.Popup);
        Status = AppearanceMath.DescribeBackground(enabled, path, imageLoaded, acrylicActive, acrylicSupported, imagePending,
            highContrast, transparencyOff: !transparencyOn);
        if (micaActive) Status = "已启用系统 Mica 背景（系统按桌面壁纸取色；已选图片与细调值保留，选择“图片”模式后恢复显示）。";
        else if (mode == "mica" && acrylicActive) Status = "本机无法使用 Mica，已改用 Acrylic。" + Status;
        else if (mode is "mica" or "acrylic") Status = "已选系统材质，图片暂不显示。" + Status;
        if (active && opacities.Scrim >= 1) Status += "背景遮罩为 100%，图片或材质被完全盖住；调低“背景不透明度”后才会显示。";
    }

    private static void LoadPlain(MainWindow window, string path)
    {
        try
        {
            var bitmap = new BitmapImage();
            _image = bitmap;
            bitmap.ImageOpened += (_, _) =>
            {
                if (!ReferenceEquals(_image, bitmap)) return;
                _imageReady = true;
                ApplyBackground(window, _current);
                Changed?.Invoke();
            };
            bitmap.ImageFailed += (_, _) =>
            {
                if (!ReferenceEquals(_image, bitmap)) return;
                _imageFailed = true;
                _imageReady = false;
                ApplyBackground(window, _current);
                Changed?.Invoke();
            };
            bitmap.UriSource = new Uri(System.IO.Path.GetFullPath(path));
        }
        catch (Exception) { _imageFailed = true; }
    }

    /// <summary>Decodes and blurs off the UI thread; a result for an older picture/radius (the generation moved on) is dropped.</summary>
    private static async void LoadBlurred(MainWindow window, string path, int radius)
    {
        _blurPending = true;
        var generation = _generation;
        try
        {
            var bitmap = await ImageBlur.LoadAsync(path, radius);
            if (generation != _generation || window.IsClosed) return;
            _image = bitmap;
            _imageReady = true;
        }
        catch (Exception)
        {
            if (generation != _generation) return;
            _imageFailed = true;
        }
        _blurPending = false;
        ApplyBackground(window, _current);
        Changed?.Invoke();
    }
}
