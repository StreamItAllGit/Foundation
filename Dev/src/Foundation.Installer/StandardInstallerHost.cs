// @module: Foundation.Installer.StandardInstallerHost
// @purpose: Turnkey 4-Pillar Single-EXE setup host supporting NativeAOT Win32 wizard, CLI flags, payload overrides,
//           and private pre release notices with ExitCode=3 containment.
// @depends-on: System, System.Collections.Generic, System.Diagnostics, System.IO, System.Net, System.Net.Http,
//              System.Reflection, System.Runtime.InteropServices, System.Threading, System.Threading.Tasks,
//              Foundation.Core
// @exports: StandardInstallerPayloadOptions, StandardInstallerHost, StandardInstallerHost.RunWithPayloadOverrides

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;
using Foundation.Core;

namespace Foundation.Installer;

public sealed record StandardInstallerPayloadOptions(
    string EmbeddedPayloadResourceName,
    string PayloadUrlEnvVar,
    bool AllowPrivateBetaNotice = true);

public static class StandardInstallerHost
{
    private const int AttachParentProcess = -1;
    private static readonly HttpClient SharedProbeClient = new(
        new SocketsHttpHandler { AllowAutoRedirect = false, PooledConnectionLifetime = TimeSpan.FromMinutes(2) })
    {
        Timeout = TimeSpan.FromSeconds(2)
    };

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool AttachConsole(int dwProcessId);
    [DllImport("user32.dll", EntryPoint = "MessageBoxW", CharSet = CharSet.Unicode)]
    private static extern int ShowNativeMessageBox(IntPtr hWnd, string text, string caption, uint type);

    public static int Run(InstallerAppDescriptor descriptor, string[] args, Assembly? payloadAssembly = null) =>
        RunWithResult(descriptor, args, payloadAssembly ?? Assembly.GetCallingAssembly()).ExitCode;

    public static int RunWithPayloadOverrides(
        InstallerAppDescriptor baseDescriptor,
        string[] args,
        Assembly? payloadAssembly = null,
        StandardInstallerPayloadOptions? payloadOptions = null)
    {
        ArgumentNullException.ThrowIfNull(baseDescriptor);
        ArgumentNullException.ThrowIfNull(payloadOptions);
        args ??= Array.Empty<string>();
        if (!TryStripPayloadOverrideArgs(
            args,
            out string[] hostArgs,
            out string? urlOverride,
            out bool allowLoopback,
            out string? err))
        {
            Console.Error.WriteLine(err ?? "Invalid installer CLI option.");
            return 2;
        }

        Assembly resolvedAssembly = payloadAssembly ?? Assembly.GetCallingAssembly();
        InstallerMarkupManifest? markup = InstallerManifestStore.TryLoadFromDirectoryOrAssembly(
            AppContext.BaseDirectory,
            resolvedAssembly);
        InstallerAppDescriptor effective = markup is not null
            ? InstallerManifestStore.ApplyToDescriptor(baseDescriptor, markup)
            : baseDescriptor;
        string? embeddedName = !string.IsNullOrWhiteSpace(payloadOptions.EmbeddedPayloadResourceName)
            ? payloadOptions.EmbeddedPayloadResourceName
            : effective.EmbeddedPayloadResourceName;

        if (!string.IsNullOrWhiteSpace(embeddedName) && resolvedAssembly.GetManifestResourceInfo(embeddedName) != null)
        {
            effective = effective with { InstallerDeliveryKind = InstallerDeliveryKinds.OfflineSetup };
        }

        string? effectiveUrl = !string.IsNullOrWhiteSpace(urlOverride)
            ? urlOverride.Trim()
            : (!string.IsNullOrWhiteSpace(payloadOptions.PayloadUrlEnvVar)
                ? Environment.GetEnvironmentVariable(payloadOptions.PayloadUrlEnvVar)?.Trim()
                : null);

        if (!string.IsNullOrWhiteSpace(effectiveUrl))
            effective = effective with { PayloadDownloadUrl = effectiveUrl };
        InstallerCliOptions cli;

        try
        {
            cli = InstallerEngine.ParseCliArgs(hostArgs, effective);
        }
        catch (Exception parseEx) when (parseEx is ArgumentException or FormatException)
        {
            Console.Error.WriteLine($"Setup argument error: {parseEx.Message}");
            return 2;
        }

        bool hasUrlOverride = !string.IsNullOrWhiteSpace(urlOverride) && effective.IsOnlineSetup;
        bool forceCliFlow = hasUrlOverride && !cli.ShowVersion && !cli.ShowHelp && !cli.Uninstall;
        string[] effectiveHostArgs = hostArgs;

        if (effective.IsOnlineSetup &&
            !hasUrlOverride &&
            !cli.ShowVersion &&
            !cli.ShowHelp &&
            !cli.Uninstall &&
            string.IsNullOrWhiteSpace(cli.OfflineBundlePath) &&
            string.IsNullOrWhiteSpace(cli.PayloadPath))
        {
            string? siblingZip = TryResolveSiblingPortableBundle(effective);
            if (!string.IsNullOrWhiteSpace(siblingZip))
                effectiveHostArgs = [.. hostArgs, "--offline-bundle", siblingZip];
            else if (payloadOptions.AllowPrivateBetaNotice &&
                     !cli.Silent && !cli.DryRun && !cli.VerifyOnly &&
                     !IsIsolatedProcess() &&
                     IsPrivateBetaGithubFourOhFour(effective))
            {
                string expectedZip = FirstPayloadFileName(effective)
                    ?? $"{effective.ProductName}-v{effective.Version}-win-x64-Portable.zip";
                string msg =
                    $"{effective.DisplayName} v{effective.Version} is currently a private pre-release.\n\n" +
                    $"The online release package could not be downloaded cleanly because the repository is private." +
                    $"\n\nTo install now, either:\n" +
                    $"• Run {effective.ProductName}-Offline-Setup-v{effective.Version}-win-x64.exe, or\n" +
                    $"• Place {expectedZip} in the same folder as this Online Setup and run it again.";
                Console.Error.WriteLine(msg);
                if (Environment.UserInteractive && OperatingSystem.IsWindows())
                {
                    _ = ShowNativeMessageBox(
                        IntPtr.Zero,
                        msg,
                        $"{effective.DisplayName} Private Pre-Release Setup",
                        0x00000040u);
                }

                return 1;
            }
        }

        return RunWithResult(
            effective,
            effectiveHostArgs,
            resolvedAssembly,
            allowLoopbackHttpOverride: forceCliFlow && allowLoopback,
            applyManifest: false,
            forceCli: forceCliFlow).ExitCode;
    }

    public static InstallerHostRunResult RunWithResult(
        InstallerAppDescriptor descriptor,
        string[] args,
        Assembly? payloadAssembly = null,
        bool allowLoopbackHttpOverride = false,
        bool applyManifest = true,
        bool forceCli = false)
    {
        ArgumentNullException.ThrowIfNull(descriptor);
        args ??= Array.Empty<string>();
        Assembly resolvedAssembly = payloadAssembly ?? Assembly.GetCallingAssembly();
        InstallerMarkupManifest? markup = applyManifest
            ? InstallerManifestStore.TryLoadFromDirectoryOrAssembly(AppContext.BaseDirectory, resolvedAssembly)
            : null;
        InstallerAppDescriptor effectiveDescriptor = markup is not null
            ? InstallerManifestStore.ApplyToDescriptor(descriptor, markup)
            : descriptor;

        if (args.Length > 0 && OperatingSystem.IsWindows())
        {
            try
            {
                if (!Console.IsOutputRedirected && !Console.IsErrorRedirected)
                    AttachConsole(AttachParentProcess);
            }
            catch (Exception ex)
            {
                _ = ex; // Console attachment is optional under non-console test runners or GUI parents.
            }
        }

        InstallerCliOptions cli;
        try
        {
            cli = InstallerEngine.ParseCliArgs(args, effectiveDescriptor);
        }
        catch (Exception parseEx)
        {
            Console.Error.WriteLine($"Setup argument error: {parseEx.Message}");
            return new InstallerHostRunResult(2);
        }

        if (cli.ShowVersion)
        {
            Console.WriteLine(effectiveDescriptor.Version);
            return new InstallerHostRunResult(0);
        }

        if (cli.ShowHelp)
        {
            PrintBanner(effectiveDescriptor);
            PrintUsage(effectiveDescriptor);
            return new InstallerHostRunResult(0);
        }

        InstallerRuntimeContext? ctx = null;
        try
        {
            ctx = new InstallerRuntimeContext(
                cliDataDir: cli.DataDir,
                cliConfigPath: cli.ConfigPath,
                cliLogDir: cli.LogDir,
                dryRun: cli.DryRun,
                envPrefix: effectiveDescriptor.EnvPrefix);

            bool effectiveAutoStart = effectiveDescriptor.AllowAutoStart && cli.AutoStart;
            if (cli.AutoStart && !effectiveDescriptor.AllowAutoStart)
            {
                ctx.WriteLog("WARN", $"--autostart ignored for {effectiveDescriptor.ProductName}" +
                " because AllowAutoStart is false.");

                if (!cli.Silent)
                {
                    Console.WriteLine($"Warning: --autostart ignored because {effectiveDescriptor.DisplayName}" +
                    " disallows Startup registration.");
                }
            }

            bool explicitMigrate = cli.MigrateLegacy || (ctx.ConfigOverride?.MigrateLegacy ?? false);
            bool showLegacy = effectiveDescriptor.AllowLegacyMigration || explicitMigrate;
            bool isNonInteractive = cli.Silent || ctx.IsIsolatedTestProcess;

            if (!forceCli &&
                !isNonInteractive &&
                !cli.DryRun &&
                !cli.VerifyOnly &&
                string.IsNullOrWhiteSpace(cli.InstallDir) &&
                OperatingSystem.IsWindows())
            {
                Win32Native.TryEnablePerMonitorV2DpiAwareness();
                var guiEngine = new InstallerEngine(effectiveDescriptor, ctx, resolvedAssembly);
                using var wizard = new InstallerWizardForm(
                    engine: guiEngine,
                    ctx: ctx,
                    initialInstallDir: cli.InstallDir,
                    externalPayloadPath: cli.PayloadPath,
                    isUninstallMode: cli.Uninstall,
                    initialCreateShortcuts: !cli.NoShortcuts,
                    initialAutoStart: effectiveAutoStart,
                    initialLaunchAfter: !cli.NoLaunch,
                    initialPurgeData: cli.PurgeData,
                    initialProfileId: cli.ProfileId,
                    initialSecondaryDir: cli.SecondaryDir,
                    secondaryFlagName: cli.SecondaryFlagName,
                    initialMigrateLegacy: explicitMigrate,
                    showLegacyMigration: showLegacy,
                    payloadAssembly: resolvedAssembly,
                    offlineBundlePath: cli.OfflineBundlePath);
                wizard.RunDialog();
                return new InstallerHostRunResult(wizard.ExitCode, ctx.LogDirectory);
            }

            return SynchronizationContext.Current != null
                ? Task.Run(() => RunCliFlowAsync(effectiveDescriptor, ctx, resolvedAssembly, cli,
                    effectiveAutoStart, explicitMigrate, allowLoopbackHttpOverride)).GetAwaiter().GetResult()
                : RunCliFlowAsync(effectiveDescriptor, ctx, resolvedAssembly, cli,
                    effectiveAutoStart, explicitMigrate, allowLoopbackHttpOverride).GetAwaiter().GetResult();
        }
        catch (Exception ex)
        {
            int exitCode = SandboxEnvironmentSeam.IsContainmentViolation(ex)
                ? SandboxEnvironmentSeam.ContainmentExitCode
                : 1;
            ctx?.WriteLog("ERROR", $"Installer host failed (ExitCode={exitCode}): {ex.Message}");
            Console.Error.WriteLine($"Setup error: {ex.Message}");
            return new InstallerHostRunResult(exitCode, ctx?.LogDirectory);
        }
    }

    private static async Task<InstallerHostRunResult> RunCliFlowAsync(
        InstallerAppDescriptor descriptor,
        InstallerRuntimeContext ctx,
        Assembly payloadAssembly,
        InstallerCliOptions cli,
        bool autoStart,
        bool migrateLegacy,
        bool allowLoopbackHttpOverride)
    {
        if (!cli.Silent)
            PrintBanner(descriptor);

        try
        {
            bool loopbackOk = allowLoopbackHttpOverride &&
                              Uri.TryCreate(descriptor.PayloadDownloadUrl, UriKind.Absolute, out Uri? payloadUri) &&
                              payloadUri.Scheme is "http" or "https" &&
                              payloadUri.IsLoopback &&
                              (ctx.IsStage1Isolated || ctx.IsSandboxActive);
            var engine =
                new InstallerEngine(descriptor, ctx, payloadAssembly) { AllowLoopbackHttpForTesting = loopbackOk };

            if (cli.VerifyOnly)
            {
                var verify = await engine.VerifyPayloadAsync(cli.PayloadPath, cli.OfflineBundlePath, cli.ProfileId);
                Console.WriteLine(verify.Message);
                return new InstallerHostRunResult(verify.Valid ? 0 : 1, ctx.LogDirectory);
            }

            if (cli.Uninstall)
            {
                var unRes = await engine.UninstallAsync(cli.InstallDir, cli.PurgeData);
                Console.WriteLine(unRes.Message);
                return new InstallerHostRunResult(unRes.Success ? 0 : 1, ctx.LogDirectory, unRes);
            }

            var res = await engine.InstallAsync(new InstallerInstallOptions(
                ExplicitInstallDir: cli.InstallDir,
                CreateShortcuts: !cli.NoShortcuts,
                RegisterAutoStart: autoStart,
                ExternalPayloadPath: cli.PayloadPath,
                InstallProfile: cli.ProfileId,
                SecondaryInstallDir: cli.SecondaryDir,
                SecondaryFlagName: cli.SecondaryFlagName,
                MigrateLegacy: migrateLegacy)
            {
                OfflineBundlePath = cli.OfflineBundlePath
            });

            Console.WriteLine(res.Message);
            if (!res.Success)
            {
                return new InstallerHostRunResult(1, ctx.LogDirectory, res);
            }

            if ((cli.LaunchAfter || res.WasRunningBeforeInstall)
                && !cli.NoLaunch && !cli.DryRun && !ctx.ShouldSuppressHostMutations)
            {
                string installedExe = engine.ResolveInstalledExecutablePath(res.InstallDirectory);
                if (ctx.IsSandboxActive)
                    installedExe = SandboxEnvironmentSeam.AssertSandboxPathIfActive(installedExe, ctx.Sandbox);
                if (File.Exists(installedExe))
                {
                    Process.Start(new ProcessStartInfo
                    {
                        FileName = installedExe,
                        WorkingDirectory = res.InstallDirectory,
                        UseShellExecute = true
                    });
                }
            }

            return new InstallerHostRunResult(0, ctx.LogDirectory, res);
        }
        catch (Exception ex)
        {
            int exitCode = SandboxEnvironmentSeam.IsContainmentViolation(ex)
                ? SandboxEnvironmentSeam.ContainmentExitCode
                : 1;
            ctx.WriteLog("ERROR", $"Installer failed (ExitCode={exitCode}): {ex.Message}");
            Console.Error.WriteLine($"Setup error: {ex.Message}");
            return new InstallerHostRunResult(exitCode, ctx.LogDirectory);
        }
    }

    private static string? FirstPayloadFileName(InstallerAppDescriptor descriptor)
    {
        if (descriptor.PayloadAssets is not { Count: > 0 } assets) return null;

        for (int i = 0; i < assets.Count; i++)
        {
            if (!string.IsNullOrWhiteSpace(assets[i].FileName))
                return assets[i].FileName;
        }

        return null;
    }

    private static string? TryResolveSiblingPortableBundle(InstallerAppDescriptor descriptor)
    {
        string? fileName = FirstPayloadFileName(descriptor);
        if (string.IsNullOrWhiteSpace(fileName)) return null;

        string? processDir = !string.IsNullOrWhiteSpace(Environment.ProcessPath)
            ? Path.GetDirectoryName(Environment.ProcessPath)
            : null;

        foreach (string? dir in new[] { processDir, AppContext.BaseDirectory })
        {
            if (string.IsNullOrWhiteSpace(dir)) continue;

            string candidate = Path.Combine(dir, fileName);
            if (File.Exists(candidate))
                return candidate;
        }

        return null;
    }

    private static bool IsTruthyEnv(string name)
    {
        string? val = Environment.GetEnvironmentVariable(name)?.Trim();
        return string.Equals(val, "1", StringComparison.Ordinal) ||
               string.Equals(val, "true", StringComparison.OrdinalIgnoreCase) ||
               string.Equals(val, "yes", StringComparison.OrdinalIgnoreCase);
    }

    private static bool IsIsolatedProcess() =>
        IsTruthyEnv("APP_ISOLATED_TEST") ||
        !string.IsNullOrWhiteSpace(Environment.GetEnvironmentVariable("FOUNDATION_SANDBOX_ROOT"));

    private static bool IsPrivateBetaGithubFourOhFour(InstallerAppDescriptor descriptor)
    {
        string? fileName = FirstPayloadFileName(descriptor);
        if (string.IsNullOrWhiteSpace(descriptor.PayloadDownloadUrl) || string.IsNullOrWhiteSpace(fileName))
            return false;

        string probeUrl = $"{descriptor.PayloadDownloadUrl.TrimEnd('/')}/{Uri.EscapeDataString(fileName)}";
        if (!Uri.TryCreate(probeUrl, UriKind.Absolute, out Uri? url) ||
            !string.Equals(url.Scheme, Uri.UriSchemeHttps, StringComparison.OrdinalIgnoreCase) ||
            !url.IsDefaultPort ||
            !string.IsNullOrEmpty(url.UserInfo) ||
            !(url.Host.Equals("github.com", StringComparison.OrdinalIgnoreCase) ||
              url.Host.EndsWith(".github.com", StringComparison.OrdinalIgnoreCase)))
        {
            return false;
        }

        try
        {
            using var req = new HttpRequestMessage(HttpMethod.Head, url);
            using HttpResponseMessage resp = SharedProbeClient.Send(req);
            return resp.StatusCode == HttpStatusCode.NotFound;
        }
        catch (Exception ex) when (ex is HttpRequestException or TaskCanceledException or InvalidOperationException)
        {
            return false;
        }
    }

    private static bool TryUnwrapMatchedQuotes(string raw, out string unwrapped)
    {
        unwrapped = raw;
        if (raw.StartsWith('"') != raw.EndsWith('"')) return false;
        if (raw.Length >= 2 && raw.StartsWith('"') && raw.EndsWith('"'))
        {
            unwrapped = raw[1..^1];
            return !unwrapped.Contains('"');
        }

        return !raw.Contains('"');
    }

    private static bool TryStripPayloadOverrideArgs(
        string[] args,
        out string[] strippedArgs,
        out string? payloadUrlOverride,
        out bool allowLoopback,
        out string? error)
    {
        List<string> list = new(args.Length);
        payloadUrlOverride = null;
        allowLoopback = false;
        error = null;

        for (int i = 0; i < args.Length; i++)
        {
            string? a = args[i];
            if (a is null) continue;
            if (a.Equals("--payload-url", StringComparison.OrdinalIgnoreCase))
            {
                if (i + 1 >= args.Length ||
                string.IsNullOrWhiteSpace(args[i + 1]) ||
                args[i + 1].StartsWith("--", StringComparison.Ordinal))
                {
                    strippedArgs = Array.Empty<string>();
                    error = "Missing value for --payload-url.";
                    return false;
                }

                payloadUrlOverride = args[++i].Trim();
            }
            else if (a.StartsWith("--payload-url=", StringComparison.OrdinalIgnoreCase))
            {
                string rawVal = a["--payload-url=".Length..].Trim();
                if (!TryUnwrapMatchedQuotes(rawVal, out string val) ||
                    string.IsNullOrWhiteSpace(val) ||
                    val.StartsWith("--", StringComparison.Ordinal))
                {
                    strippedArgs = Array.Empty<string>();
                    error = "Invalid or empty value for --payload-url=.";
                    return false;
                }

                payloadUrlOverride = val;
            }
            else if (a.Equals("--allow-loopback", StringComparison.OrdinalIgnoreCase))
                allowLoopback = true;
            else
                list.Add(a);
        }

        strippedArgs = list.ToArray();
        return true;
    }

    private static void PrintBanner(InstallerAppDescriptor descriptor)
    {
        Console.WriteLine("=================================================================");
        Console.WriteLine($"  {descriptor.DisplayName} Setup & Self-Contained Installer (v{descriptor.Version})");
        Console.WriteLine("=================================================================");
        Console.WriteLine();
    }

    private static void PrintUsage(InstallerAppDescriptor descriptor)
    {
        Console.WriteLine($"Usage: {descriptor.ProductName}-Setup.exe [--install-dir <dir>] " +
        $"[--profile <lightweight|full|custom>] [--offline-bundle <zipOrDir>] [--reengine-dir <dir>] " +
        $"[--suite-dir <dir>] [--migrate-legacy] [--silent] [--verify] [--uninstall] [--purge-data] " +
        $"[--dry-run] [--data-dir <dir>] [--log-dir <dir>] [--config <path>]");
    }
}
