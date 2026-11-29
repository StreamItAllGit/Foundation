// @module: Foundation.Tests.FoundationV060DaemonAndUpdaterTests
// @purpose: Verifies v0.6.0 TrayDaemonHost lifecycle/zombie-cleanup/busy-badge HICON disposal, LauncherSelfUpdater Standard 41 security/SHA-256/signature/handoff, and PidSafeLockfile shared-handle teardown.
// @depends-on: Xunit, Foundation.Core, Foundation.Launcher, Foundation.UI
// @exports: FoundationV060DaemonAndUpdaterTests

using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Foundation.Core;
using Foundation.Launcher;
using Foundation.UI.Desktop;
using Xunit;

namespace Foundation.Tests;

public sealed class FoundationV060DaemonAndUpdaterTests : IDisposable
{
    private readonly string _tempDir;

    public FoundationV060DaemonAndUpdaterTests()
    {
        _tempDir = Path.Combine(Path.GetTempPath(), "FoundationV060Tests_" + Guid.NewGuid().ToString("N")[..8]);
        Directory.CreateDirectory(_tempDir);
    }

    public void Dispose()
    {
        try
        {
            if (Directory.Exists(_tempDir)) Directory.Delete(_tempDir, recursive: true);
        }
        catch
        {
            /* best-effort temp cleanup */
        }
    }

    [Fact]
    public void TrayDaemonHost_BreaksZombieLock_RejectsLiveDuplicate_ClampsTooltip_And_CleansUp()
    {
        string lockPath = Path.Combine(_tempDir, "daemon.lock");
        var stale = new PidSafeLockEnvelope
        {
            SchemaVersion = 1,
            AppId = "stale-daemon",
            Pid = 999991,
            ProcessStartTimeUtc = "2020-01-01T00:00:00.000Z",
            HostName = Environment.MachineName,
            Operation = "tray-daemon",
            AcquiredAtUtc = "2020-01-01T00:00:00.000Z",
            HeartbeatAtUtc = "2020-01-01T00:00:00.000Z",
            ExpiresAtUtc = "2099-01-01T00:00:00.000Z"
        };
        File.WriteAllText(lockPath, JsonSerializer.Serialize(stale), new UTF8Encoding(false));

        using var bmp = new Bitmap(16, 16);
        using Icon baseIcon = Icon.FromHandle(bmp.GetHicon());
        var adapter1 = new HeadlessTrayIconAdapter();
        bool triggered = false;
        string longName = new('A', 80);

        var opts = new TrayDaemonOptions
        {
            AppId = "foundation-v060-daemon",
            DisplayName = longName,
            LockFilePath = lockPath,
            BaseIcon = baseIcon
        };
        var menu = new[]
        {
            new TrayMenuItemDescriptor("open", "Open", () => triggered = true),
            new TrayMenuItemDescriptor("sep", "-", IsSeparator: true),
            new TrayMenuItemDescriptor("quit", "Quit")
        };

        using var host1 = new TrayDaemonHost(opts, adapter1, menu);
        Assert.True(host1.Start());
        Assert.True(host1.IsRunning);
        Assert.True(adapter1.Visible);
        Assert.Equal(63, adapter1.Tooltip.Length);
        Assert.True(adapter1.InvokeMenuItem("open"));
        Assert.True(triggered);

        host1.SetBusy(true);
        Assert.True(adapter1.IsBusy);
        Assert.NotSame(baseIcon, adapter1.Icon);
        host1.SetBusy(false);
        Assert.False(adapter1.IsBusy);
        Assert.Same(baseIcon, adapter1.Icon);
        host1.RefreshHeartbeat();

        var adapter2 = new HeadlessTrayIconAdapter();
        using var host2 = new TrayDaemonHost(opts, adapter2);
        Assert.False(host2.Start());
        Assert.False(adapter2.Visible);

        host1.Stop();
        Assert.False(host1.IsRunning);
        Assert.False(adapter1.Visible);
        Assert.True(adapter1.IsDisposed);
        Assert.False(PidSafeLockfile.IsLockedByLiveProcess(lockPath, out _));
    }

    [Fact]
    public async Task LauncherSelfUpdater_ChecksFeed_StagesVerifiedUpdate_And_RejectsTamperedHashOrSignature()
    {
        byte[] payloadBytes = Encoding.UTF8.GetBytes("FOUNDATION-UPDATER-TEST-PAYLOAD-V060");
        string validSha = Convert.ToHexString(SHA256.HashData(payloadBytes)).ToLowerInvariant();
        string sumsText = $"{validSha}  DemoApp-v0.6.0-Setup.exe\n";
        string feedJson = JsonSerializer.Serialize(new
        {
            tag_name = "v0.6.0",
            html_url = "https://github.com/StreamItAllGit/Foundation/releases/tag/v0.6.0",
            prerelease = true,
            body = "Release notes v0.6.0",
            assets = new[]
            {
                new { name = "DemoApp-v0.6.0-Setup.exe", browser_download_url = "https://127.0.0.1:8443/DemoApp-v0.6.0-Setup.exe", size = (long)payloadBytes.Length },
                new { name = "SHA256SUMS.txt", browser_download_url = "https://127.0.0.1:8443/SHA256SUMS.txt", size = (long)sumsText.Length }
            }
        });

        using var handler = new StubFeedHandler(new Dictionary<string, (HttpStatusCode Code, byte[] Body)>(StringComparer.OrdinalIgnoreCase)
        {
            ["https://127.0.0.1:8443/releases/latest"] = (HttpStatusCode.OK, Encoding.UTF8.GetBytes(feedJson)),
            ["https://127.0.0.1:8443/SHA256SUMS.txt"] = (HttpStatusCode.OK, Encoding.UTF8.GetBytes(sumsText)),
            ["https://127.0.0.1:8443/DemoApp-v0.6.0-Setup.exe"] = (HttpStatusCode.OK, payloadBytes)
        });

        string stagingDir = Path.Combine(_tempDir, "staging");
        var options = new LauncherUpdateOptions
        {
            ProductName = "DemoApp",
            CurrentVersion = "0.5.6",
            ReleaseFeedUrl = "https://127.0.0.1:8443/releases/latest",
            StagingDirectory = stagingDir,
            PreferredAssetSuffix = "-Setup.exe",
            AllowLoopbackHttpForTesting = true,
            RequireExpectedSha256 = true,
            RequireDiskHeadroomCheck = false
        };

        LauncherUpdateCheckResult check = await LauncherSelfUpdater.CheckForUpdateAsync(options, handler);
        Assert.True(check.IsUpdateAvailable);
        Assert.Equal("0.6.0", check.LatestVersion);
        Assert.Equal("https://github.com/StreamItAllGit/Foundation/releases/tag/v0.6.0", check.ReleaseUrl);
        Assert.Equal(validSha, check.ExpectedSha256);

        string checkJson = JsonSerializer.Serialize(check, new JsonSerializerOptions());
        Assert.Contains("\"latestVersion\"", checkJson);
        Assert.Contains("\"releaseUrl\"", checkJson);
        Assert.Contains("\"isUpdateAvailable\"", checkJson);

        LauncherStagedUpdateResult staged = await LauncherSelfUpdater.StageVerifiedUpdateAsync(
            check,
            options with { RequireAuthenticodeSignature = true },
            handler,
            signatureVerifier: _ => true);
        Assert.True(File.Exists(staged.StagedFilePath));
        Assert.True(File.Exists(staged.HandoffManifestPath));
        Assert.True(staged.IsSignatureVerified);
        Assert.Equal(validSha, staged.VerifiedSha256);
        Assert.False(File.Exists(staged.StagedFilePath + ".part"));

        string handoffJson = File.ReadAllText(staged.HandoffManifestPath);
        using (var handoffDoc = JsonDocument.Parse(handoffJson))
        {
            JsonElement hr = handoffDoc.RootElement;
            Assert.Equal(staged.StagedFilePath, hr.GetProperty("stagedUpdatePath").GetString());
            Assert.Equal(validSha, hr.GetProperty("sha256Hex").GetString());
            Assert.Equal("0.6.0", hr.GetProperty("latestVersion").GetString());
            Assert.True(hr.GetProperty("isUpdateAvailable").GetBoolean());
            Assert.False(string.IsNullOrWhiteSpace(hr.GetProperty("verifiedAtUtc").GetString()));
            Assert.False(string.IsNullOrWhiteSpace(hr.GetProperty("createdAtUtc").GetString()));
            Assert.False(hr.TryGetProperty("sha256", out _));
            Assert.False(hr.TryGetProperty("stagedFilePath", out _));
            Assert.False(hr.TryGetProperty("stagedAtUtc", out _));
        }

        string tamperedStaging = Path.Combine(_tempDir, "staging-bad-hash");
        await Assert.ThrowsAsync<InvalidDataException>(() => LauncherSelfUpdater.StageVerifiedUpdateAsync(
            check,
            options with { StagingDirectory = tamperedStaging, ExpectedSha256 = new string('0', 64) },
            handler));
        Assert.False(File.Exists(Path.Combine(tamperedStaging, "DemoApp-v0.6.0-Setup.exe")));
        Assert.False(File.Exists(Path.Combine(tamperedStaging, "DemoApp-v0.6.0-Setup.exe.part")));

        string badSigStaging = Path.Combine(_tempDir, "staging-bad-sig");
        await Assert.ThrowsAsync<UnauthorizedAccessException>(() => LauncherSelfUpdater.StageVerifiedUpdateAsync(
            check,
            options with { StagingDirectory = badSigStaging, RequireAuthenticodeSignature = true },
            handler,
            signatureVerifier: _ => false));
        Assert.False(File.Exists(Path.Combine(badSigStaging, "DemoApp-v0.6.0-Setup.exe")));
        Assert.False(File.Exists(Path.Combine(badSigStaging, "DemoApp-v0.6.0-Setup.exe.part")));

        string liveProgramsDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "DemoApp");
        await Assert.ThrowsAsync<InvalidOperationException>(() => LauncherSelfUpdater.StageVerifiedUpdateAsync(
            check,
            options with { StagingDirectory = liveProgramsDir },
            handler));

        await Assert.ThrowsAsync<InvalidOperationException>(() => LauncherSelfUpdater.CheckForUpdateAsync(
            options with { ReleaseFeedUrl = "http://example.com/releases", AllowLoopbackHttpForTesting = false },
            handler));
    }

    [Fact]
    public void PidSafeLockfile_Dispose_ClearsSharedLockEvenUnderConcurrentReader()
    {
        string lockPath = Path.Combine(_tempDir, "shared-contention.lock");
        var handle = PidSafeLockfile.Acquire(lockPath, "foundation-test", "shared-dispose");
        using var concurrentReader = new FileStream(lockPath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
        handle.Dispose();
        Assert.False(PidSafeLockfile.IsLockedByLiveProcess(lockPath, out _));
    }

    private sealed class StubFeedHandler(IReadOnlyDictionary<string, (HttpStatusCode Code, byte[] Body)> responses) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            string url = request.RequestUri!.ToString();
            if (!responses.TryGetValue(url, out var hit))
            {
                return Task.FromResult(new HttpResponseMessage(HttpStatusCode.NotFound));
            }
            return Task.FromResult(new HttpResponseMessage(hit.Code) { Content = new ByteArrayContent(hit.Body) });
        }
    }
}
