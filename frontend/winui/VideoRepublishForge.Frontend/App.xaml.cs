using Microsoft.UI.Xaml;
using System.Text.Json;
using VideoRepublishForge.Contracts;

namespace VideoRepublishForge.Frontend;

/// <summary>
/// Prototype application. It never reads real configuration, never starts the Python host and
/// never touches local_data: all content is synthetic (plan section 6, P1).
/// </summary>
public partial class App : Application
{
    public static MainWindow? MainWindow { get; private set; }
    public static BridgeClient? Bridge { get; private set; }
    public static Task<JsonElement>? BridgeBootstrap { get; private set; }

    public App()
    {
        InitializeComponent();
        UnhandledException += (_, e) =>
        {
            // Prototype diagnostics only: debugger output plus one stderr line (stdout is the bridge pipe).
            System.Diagnostics.Debug.WriteLine($"Unhandled exception: {e.Exception}");
            ReportFault("xaml", e.Exception);
        };
        AppDomain.CurrentDomain.UnhandledException += (_, e) =>
            ReportFault(e.IsTerminating ? "appdomain-fatal" : "appdomain", e.ExceptionObject as Exception);
        TaskScheduler.UnobservedTaskException += (_, e) => ReportFault("task", e.Exception);
    }

    /// <summary>One bounded stderr line: source, exception type, HRESULT and first message line. Never stdout.</summary>
    private static void ReportFault(string source, Exception? exception)
    {
        try
        {
            // A page built by reflection (Activator.CreateInstance) throws a wrapper: report what the constructor threw.
            while (exception is System.Reflection.TargetInvocationException { InnerException: { } inner }) exception = inner;
            if (exception is AggregateException { InnerExceptions.Count: 1 } aggregate) exception = aggregate.InnerExceptions[0];
            var message = (exception?.Message ?? string.Empty).Split('\n')[0].Trim();
            if (message.Length > 200)
            {
                message = message[..200];
            }
            // Method names and line numbers only (no file paths or values): enough to locate the throwing frame.
            var frames = new System.Diagnostics.StackTrace(exception ?? new Exception(), true).GetFrames()
                .Select(frame => (Method: frame.GetMethod(), Line: frame.GetFileLineNumber()))
                .Where(item => item.Method?.DeclaringType?.Namespace?.StartsWith("VideoRepublishForge", StringComparison.Ordinal) == true)
                .Take(5)
                .Select(item => $"{item.Method!.DeclaringType?.Name}.{item.Method.Name}" + (item.Line > 0 ? $":{item.Line}" : string.Empty));
            Console.Error.WriteLine(
                $"[frontend] unhandled exception source={source} type={exception?.GetType().FullName ?? "unknown"} " +
                $"hresult=0x{(exception?.HResult ?? 0):X8} message={message} at={string.Join(" < ", frames)}");
        }
        catch
        {
            // Diagnostics must never raise a second fault.
        }
    }

    protected override void OnLaunched(LaunchActivatedEventArgs args)
    {
        var arguments = Environment.GetCommandLineArgs();
        var bridgeIndex = Array.IndexOf(arguments, "--bridge-session");
        if (bridgeIndex >= 0)
        {
            if (bridgeIndex + 1 >= arguments.Length || !Guid.TryParseExact(arguments[bridgeIndex + 1], "N", out _))
            {
                Console.Error.WriteLine("Invalid bridge launch identity. Start from main.py --frontend winui --synthetic.");
                Exit();
                return;
            }
            Bridge = new BridgeClient(Console.OpenStandardInput(), Console.OpenStandardOutput(), arguments[bridgeIndex + 1]);
            BridgeBootstrap = ConnectHostAsync(Bridge);
        }
        ReportThemeResources();
        MainWindow = new MainWindow();
        MainWindow.Activate();
    }

    /// <summary>
    /// Self check of Themes/Palette.xaml and Themes/ControlMap.xaml (see TokenRegistry.Verify), only when VRF_THEME_SELFCHECK=1. Silent when
    /// the map is wired up; otherwise one bounded stderr line per problem (never stdout, which is the bridge pipe).
    /// </summary>
    private static void ReportThemeResources()
    {
        // Opt-in (about 20 000 property reads): set VRF_THEME_SELFCHECK=1 before starting the front end.
        if (Environment.GetEnvironmentVariable("VRF_THEME_SELFCHECK") != "1") return;
        try
        {
            var issues = Infrastructure.TokenRegistry.Verify();
            Console.Error.WriteLine($"[frontend] theme resources self check: {issues.Count} issue(s)");
            foreach (var issue in issues.Take(10))
                Console.Error.WriteLine($"[frontend] theme resources: {issue}");
        }
        catch (Exception exception)
        {
            ReportFault("theme-resources", exception);
        }
    }

    private static async Task<JsonElement> ConnectHostAsync(BridgeClient bridge)
    {
        await bridge.ConnectAsync();
        return await bridge.RequestAsync("app.bootstrap", new { });
    }
}
