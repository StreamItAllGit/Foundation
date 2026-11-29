// @module: Foundation.Launcher.SelfUpdater
// @purpose: Zero-NuGet GitHub/manifest self-update check, single-pass pooled SHA-256 verification, optional Authenticode validation, and staged handoff emitter.
// @depends-on: System, System.Buffers, System.Collections.Generic, System.IO, System.Net, System.Net.Http, System.Net.Http.Headers, System.Security.Cryptography, System.Text, System.Text.Json, System.Threading, System.Threading.Tasks
// @exports: LauncherSelfUpdater

using System;
using System.Buffers;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace Foundation.Launcher;

public static class LauncherSelfUpdater
{
    private const int StreamBufferSize = 65536;
    private const string HexLower = "0123456789abcdef";
    private static readonly UTF8Encoding s_utf8NoBom = new(encoderShouldEmitUTF8Identifier: false);
    private static readonly ProductInfoHeaderValue s_userAgent = new("FoundationLauncherUpdater", "1.0");
    private static readonly MediaTypeWithQualityHeaderValue s_acceptJson = new("application/json");
    private static readonly string[] s_exeLaunchArgs = { "--silent", "--wait" };

    public static async Task<LauncherUpdateCheckResult> CheckForUpdateAsync(
        LauncherUpdateOptions options,
        HttpMessageHandler? customHandler = null,
        CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(options);
        if (!Uri.TryCreate(options.ReleaseFeedUrl?.Trim(), UriKind.Absolute, out Uri? feedUri))
        {
            throw new InvalidOperationException($"Invalid ReleaseFeedUrl '{options.ReleaseFeedUrl}'.");
        }

        using HttpClient client = LauncherUpdateSecurity.CreateHttpClient(customHandler, options.AllowLoopbackHttpForTesting);
        string json = await ReadCappedStringAsync(client, feedUri, options, LauncherUpdateSecurity.MaxJsonBytes, acceptJson: true, cancellationToken).ConfigureAwait(false);

        ParsedFeed feed = ParseFeedJson(json, options.Channel, options.PreferredAssetSuffix)
            ?? throw new InvalidDataException($"No usable release entry found at '{feedUri}'.");

        string? expectedSha256 = NormalizeHex(options.ExpectedSha256 ?? feed.AssetSha256);
        if (string.IsNullOrWhiteSpace(expectedSha256) && !string.IsNullOrWhiteSpace(feed.SumsAssetUrl) &&
            !string.IsNullOrWhiteSpace(feed.AssetName) && Uri.TryCreate(feed.SumsAssetUrl, UriKind.Absolute, out Uri? sumsUri))
        {
            string sumsBody = await ReadCappedStringAsync(client, sumsUri, options, 1024 * 1024, acceptJson: false, cancellationToken).ConfigureAwait(false);
            expectedSha256 = ParseSha256SumsForFile(sumsBody, feed.AssetName);
        }

        bool isNewer = CompareSemVer(feed.LatestVersion, options.CurrentVersion) > 0;
        return new LauncherUpdateCheckResult(
            CurrentVersion: options.CurrentVersion,
            LatestVersion: feed.LatestVersion,
            ReleaseUrl: feed.ReleaseUrl,
            IsUpdateAvailable: isNewer,
            DownloadUrl: feed.DownloadUrl,
            ExpectedFileName: feed.AssetName,
            ExpectedSizeBytes: feed.AssetSizeBytes,
            ExpectedSha256: expectedSha256,
            ReleaseNotes: feed.ReleaseNotes);
    }

    public static async Task<LauncherStagedUpdateResult> StageVerifiedUpdateAsync(
        LauncherUpdateCheckResult checkResult,
        LauncherUpdateOptions options,
        HttpMessageHandler? customHandler = null,
        Func<string, bool>? signatureVerifier = null,
        CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(checkResult);
        ArgumentNullException.ThrowIfNull(options);
        if (string.IsNullOrWhiteSpace(checkResult.DownloadUrl) || !Uri.TryCreate(checkResult.DownloadUrl, UriKind.Absolute, out Uri? dlUri))
        {
            throw new InvalidOperationException("No valid downloadUrl is present in LauncherUpdateCheckResult.");
        }

        LauncherUpdateSecurity.AssertSafeStagingDirectory(options.StagingDirectory);
        string safeFileName = Path.GetFileName(string.IsNullOrWhiteSpace(checkResult.ExpectedFileName) ? "update-payload.bin" : checkResult.ExpectedFileName);
        if (string.IsNullOrWhiteSpace(safeFileName))
        {
            throw new InvalidOperationException("Update asset filename cannot be empty.");
        }

        string stagingDir = Path.GetFullPath(options.StagingDirectory);
        Directory.CreateDirectory(stagingDir);
        string stagedPath = Path.Combine(stagingDir, safeFileName);
        string partPath = stagedPath + ".part";
        string? expectedSha = NormalizeHex(options.ExpectedSha256 ?? checkResult.ExpectedSha256);

        if (options.RequireExpectedSha256 && string.IsNullOrWhiteSpace(expectedSha))
        {
            throw new InvalidOperationException("Expected SHA-256 digest is required to stage update.");
        }

        using HttpClient client = LauncherUpdateSecurity.CreateHttpClient(customHandler, options.AllowLoopbackHttpForTesting);
        byte[] buffer = ArrayPool<byte>.Shared.Rent(StreamBufferSize);
        byte[] writeBuffer = ArrayPool<byte>.Shared.Rent(StreamBufferSize);
        bool keepPart = false;
        try
        {
            using HttpResponseMessage resp = await SendValidatedAsync(client, dlUri, options, acceptJson: false, cancellationToken).ConfigureAwait(false);
            if (!resp.IsSuccessStatusCode)
            {
                throw new IOException($"Download failed with HTTP {(int)resp.StatusCode} from '{dlUri.Host}'.");
            }

            long? contentLen = resp.Content.Headers.ContentLength ?? checkResult.ExpectedSizeBytes;
            if (options.RequireDiskHeadroomCheck && contentLen is > 0)
            {
                LauncherUpdateSecurity.AssertDiskHeadroom(stagingDir, contentLen.Value);
            }

            using var hasher = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
            long totalRead = 0;
            await using (Stream netStream = await resp.Content.ReadAsStreamAsync(cancellationToken).ConfigureAwait(false))
            await using (var fs = new FileStream(partPath, FileMode.Create, FileAccess.Write, FileShare.None, StreamBufferSize, useAsync: true))
            using (var readCts = new CancellationTokenSource())
            await using (cancellationToken.CanBeCanceled ? cancellationToken.UnsafeRegister(static s => ((CancellationTokenSource)s!).Cancel(), readCts) : default)
            {
                ValueTask pendingWrite = ValueTask.CompletedTask;
                try
                {
                    while (true)
                    {
                        readCts.CancelAfter(LauncherUpdateSecurity.ReadStallTimeout);
                        int n = await netStream.ReadAsync(buffer.AsMemory(0, StreamBufferSize), readCts.Token).ConfigureAwait(false);
                        if (!readCts.TryReset())
                        {
                            cancellationToken.ThrowIfCancellationRequested();
                        }
                        if (n == 0)
                        {
                            await pendingWrite.ConfigureAwait(false);
                            pendingWrite = ValueTask.CompletedTask;
                            break;
                        }
                        hasher.AppendData(buffer.AsSpan(0, n));
                        await pendingWrite.ConfigureAwait(false);
                        (buffer, writeBuffer) = (writeBuffer, buffer);
                        pendingWrite = fs.WriteAsync(writeBuffer.AsMemory(0, n), cancellationToken);
                        totalRead += n;
                    }
                    await fs.FlushAsync(cancellationToken).ConfigureAwait(false);
                }
                finally
                {
                    if (!pendingWrite.IsCompleted)
                    {
                        try { await pendingWrite.ConfigureAwait(false); } catch { /* surface original read exception while awaiting buffer safety */ }
                    }
                }
            }

            if (checkResult.ExpectedSizeBytes is > 0 && totalRead != checkResult.ExpectedSizeBytes.Value)
            {
                throw new InvalidDataException($"Downloaded size mismatch: expected {checkResult.ExpectedSizeBytes.Value} bytes, got {totalRead} bytes.");
            }

            string actualSha = VerifyHashAndFormatLowerHex(hasher, expectedSha, safeFileName);

            bool sigOk = signatureVerifier is not null
                ? signatureVerifier(partPath)
                : (!options.RequireAuthenticodeSignature || LauncherUpdateSecurity.VerifyAuthenticodeSignature(partPath));
            if (options.RequireAuthenticodeSignature && !sigOk)
            {
                throw new UnauthorizedAccessException($"Authenticode signature verification failed for '{safeFileName}'.");
            }

            File.Move(partPath, stagedPath, overwrite: true);
            keepPart = true;

            string nowUtc = DateTime.UtcNow.ToString("yyyy-MM-ddTHH:mm:ss.fffZ", CultureInfo.InvariantCulture);
            bool isSigVerified = options.RequireAuthenticodeSignature && sigOk;
            var handoff = new LauncherStagedHandoffManifest(
                SchemaVersion: 1,
                ProductName: options.ProductName,
                CurrentVersion: options.CurrentVersion,
                LatestVersion: checkResult.LatestVersion,
                ReleaseUrl: checkResult.ReleaseUrl,
                IsUpdateAvailable: checkResult.IsUpdateAvailable,
                StagedUpdatePath: stagedPath,
                Sha256Hex: actualSha,
                VerifiedAtUtc: isSigVerified || !string.IsNullOrWhiteSpace(expectedSha) ? nowUtc : null,
                CreatedAtUtc: nowUtc);
            string handoffPath = Path.Combine(stagingDir, "staged-update.handoff.json");
            File.WriteAllText(handoffPath, JsonSerializer.Serialize(handoff, LauncherUpdaterJsonContext.Default.LauncherStagedHandoffManifest), s_utf8NoBom);

            var launchArgs = stagedPath.EndsWith(".exe", StringComparison.OrdinalIgnoreCase)
                ? s_exeLaunchArgs
                : Array.Empty<string>();
            return new LauncherStagedUpdateResult(stagedPath, handoffPath, actualSha, isSigVerified, checkResult.LatestVersion, checkResult.ReleaseUrl, launchArgs);
        }
        finally
        {
            ArrayPool<byte>.Shared.Return(buffer);
            ArrayPool<byte>.Shared.Return(writeBuffer);
            if (!keepPart && File.Exists(partPath))
            {
                try { File.Delete(partPath); } catch { /* ensure tampered/failed partial download is removed */ }
            }
        }
    }

    public static int CompareSemVer(string left, string right)
    {
        ParseSemVer(left, out int l0, out int l1, out int l2, out ReadOnlySpan<char> lPre);
        ParseSemVer(right, out int r0, out int r1, out int r2, out ReadOnlySpan<char> rPre);
        if (l0 != r0) return l0.CompareTo(r0);
        if (l1 != r1) return l1.CompareTo(r1);
        if (l2 != r2) return l2.CompareTo(r2);
        if (lPre.IsEmpty && rPre.IsEmpty) return 0;
        if (lPre.IsEmpty) return 1;
        if (rPre.IsEmpty) return -1;
        return lPre.CompareTo(rPre, StringComparison.OrdinalIgnoreCase);
    }

    private static void ParseSemVer(string raw, out int n0, out int n1, out int n2, out ReadOnlySpan<char> pre)
    {
        ReadOnlySpan<char> s = (raw ?? string.Empty).AsSpan().Trim().TrimStart("vV");
        if (s.IndexOf('+') is int plus and >= 0) s = s[..plus];
        int dash = s.IndexOf('-');
        ReadOnlySpan<char> core = dash >= 0 ? s[..dash] : s;
        pre = dash >= 0 ? s[(dash + 1)..] : ReadOnlySpan<char>.Empty;
        n0 = n1 = n2 = 0;
        int d1 = core.IndexOf('.');
        if (d1 < 0) { _ = int.TryParse(core, NumberStyles.Integer, CultureInfo.InvariantCulture, out n0); return; }
        _ = int.TryParse(core[..d1], NumberStyles.Integer, CultureInfo.InvariantCulture, out n0);
        ReadOnlySpan<char> rest = core[(d1 + 1)..];
        int d2 = rest.IndexOf('.');
        if (d2 < 0) { _ = int.TryParse(rest, NumberStyles.Integer, CultureInfo.InvariantCulture, out n1); return; }
        _ = int.TryParse(rest[..d2], NumberStyles.Integer, CultureInfo.InvariantCulture, out n1);
        ReadOnlySpan<char> tail = rest[(d2 + 1)..];
        int d3 = tail.IndexOf('.');
        _ = int.TryParse(d3 < 0 ? tail : tail[..d3], NumberStyles.Integer, CultureInfo.InvariantCulture, out n2);
    }

    private static async Task<HttpResponseMessage> SendValidatedAsync(
        HttpClient client, Uri uri, LauncherUpdateOptions options, bool acceptJson, CancellationToken ct)
    {
        Uri current = uri;
        for (int hop = 0; hop <= LauncherUpdateSecurity.MaxRedirectHops; hop++)
        {
            LauncherUpdateSecurity.ValidateRemoteUri(current, options.AllowLoopbackHttpForTesting);
            using var req = new HttpRequestMessage(HttpMethod.Get, current);
            req.Headers.UserAgent.Add(s_userAgent);
            if (acceptJson) req.Headers.Accept.Add(s_acceptJson);
            if (options.RequestHeaders is not null)
            {
                foreach (var kv in options.RequestHeaders) req.Headers.TryAddWithoutValidation(kv.Key, kv.Value);
            }

            HttpResponseMessage resp = await client.SendAsync(req, HttpCompletionOption.ResponseHeadersRead, ct).ConfigureAwait(false);
            if ((int)resp.StatusCode is 301 or 302 or 303 or 307 or 308 && resp.Headers.Location is { } loc)
            {
                resp.Dispose();
                current = loc.IsAbsoluteUri ? loc : new Uri(current, loc);
                continue;
            }
            return resp;
        }
        throw new IOException($"Exceeded {LauncherUpdateSecurity.MaxRedirectHops} redirect hops while fetching '{uri}'.");
    }

    private static async Task<string> ReadCappedStringAsync(
        HttpClient client, Uri uri, LauncherUpdateOptions options, int maxBytes, bool acceptJson, CancellationToken ct)
    {
        using HttpResponseMessage resp = await SendValidatedAsync(client, uri, options, acceptJson, ct).ConfigureAwait(false);
        if (!resp.IsSuccessStatusCode) throw new IOException($"HTTP {(int)resp.StatusCode} from '{uri.Host}'.");
        if (resp.Content.Headers.ContentLength is > 0 && resp.Content.Headers.ContentLength > maxBytes)
        {
            throw new InvalidDataException($"Response from '{uri.Host}' exceeds {maxBytes} byte cap.");
        }
        await using Stream stream = await resp.Content.ReadAsStreamAsync(ct).ConfigureAwait(false);
        int cap = resp.Content.Headers.ContentLength is > 0 and <= int.MaxValue ? (int)resp.Content.Headers.ContentLength.Value : 4096;
        using var ms = new MemoryStream(Math.Min(cap, maxBytes));
        byte[] tmp = ArrayPool<byte>.Shared.Rent(8192);
        try
        {
            int n;
            while ((n = await stream.ReadAsync(tmp.AsMemory(0, 8192), ct).ConfigureAwait(false)) > 0)
            {
                if (ms.Length + n > maxBytes) throw new InvalidDataException($"Response from '{uri.Host}' exceeded {maxBytes} byte cap.");
                ms.Write(tmp, 0, n);
            }
            return ms.TryGetBuffer(out ArraySegment<byte> seg)
                ? Encoding.UTF8.GetString(seg.AsSpan())
                : Encoding.UTF8.GetString(ms.ToArray());
        }
        finally { ArrayPool<byte>.Shared.Return(tmp); }
    }

    private sealed record ParsedFeed(string LatestVersion, string? ReleaseUrl, string? ReleaseNotes, string? AssetName, string? DownloadUrl, long? AssetSizeBytes, string? AssetSha256, string? SumsAssetUrl);

    private static ParsedFeed? ParseFeedJson(string json, string channel, string preferredSuffix)
    {
        using JsonDocument doc = JsonDocument.Parse(json);
        JsonElement root = doc.RootElement;
        if (root.ValueKind == JsonValueKind.Array)
        {
            bool wantPre = string.Equals(channel, "prerelease", StringComparison.OrdinalIgnoreCase);
            JsonElement? chosen = null;
            foreach (JsonElement item in root.EnumerateArray())
            {
                if (item.TryGetProperty("draft", out var d) && d.ValueKind == JsonValueKind.True) continue;
                bool isPre = item.TryGetProperty("prerelease", out var p) && p.ValueKind == JsonValueKind.True;
                if (wantPre || !isPre) { chosen = item; break; }
            }
            if (chosen is null) return null;
            root = chosen.Value;
        }

        string ver = (ReadStr(root, "tag_name") ?? ReadStr(root, "latestVersion") ?? ReadStr(root, "version") ?? string.Empty).TrimStart('v', 'V');
        if (string.IsNullOrWhiteSpace(ver)) return null;
        string? relUrl = ReadStr(root, "html_url") ?? ReadStr(root, "releaseUrl");
        string? notes = ReadStr(root, "body") ?? ReadStr(root, "releaseNotes");

        string? sumsUrl = null, matchedName = null, matchedUrl = null, matchedSha = null, firstName = null, firstUrl = null, firstSha = null;
        long? matchedSize = null, firstSize = null;
        if (root.TryGetProperty("assets", out var arr) && arr.ValueKind == JsonValueKind.Array)
        {
            foreach (JsonElement a in arr.EnumerateArray())
            {
                string? name = ReadStr(a, "name") ?? ReadStr(a, "fileName");
                string? url = ReadStr(a, "browser_download_url") ?? ReadStr(a, "downloadUrl");
                if (string.IsNullOrWhiteSpace(name) || string.IsNullOrWhiteSpace(url)) continue;
                long? sz = a.TryGetProperty("size", out var s1) && s1.TryGetInt64(out long v1) ? v1
                    : (a.TryGetProperty("sizeBytes", out var s2) && s2.TryGetInt64(out long v2) ? v2 : null);
                string? sha = ReadStr(a, "sha256");

                if (name.Equals("SHA256SUMS.txt", StringComparison.OrdinalIgnoreCase)) { sumsUrl = url; continue; }
                if (firstUrl is null) { firstName = name; firstUrl = url; firstSize = sz; firstSha = sha; }
                if (matchedUrl is null && !string.IsNullOrWhiteSpace(preferredSuffix) && name.EndsWith(preferredSuffix, StringComparison.OrdinalIgnoreCase))
                {
                    matchedName = name; matchedUrl = url; matchedSize = sz; matchedSha = sha;
                }
            }
        }
        return new ParsedFeed(ver, relUrl, notes, matchedName ?? firstName, matchedUrl ?? firstUrl ?? ReadStr(root, "downloadUrl"), matchedSize ?? firstSize, matchedSha ?? firstSha, sumsUrl);
    }

    private static string? ParseSha256SumsForFile(string body, string fileName)
    {
        foreach (ReadOnlySpan<char> rawLine in body.AsSpan().EnumerateLines())
        {
            ReadOnlySpan<char> line = rawLine.Trim();
            if (line.IsEmpty) continue;
            int sep = line.IndexOfAny(' ', '\t');
            if (sep <= 0) continue;
            ReadOnlySpan<char> hash = line[..sep];
            ReadOnlySpan<char> rest = line[(sep + 1)..].Trim();
            if (rest.IsEmpty) continue;
            if (rest[0] == '*') rest = rest[1..];
            if (Path.GetFileName(rest).Equals(fileName.AsSpan(), StringComparison.OrdinalIgnoreCase))
            {
                return NormalizeHex(hash.ToString());
            }
        }
        return null;
    }

    private static string VerifyHashAndFormatLowerHex(IncrementalHash hasher, string? expectedSha, string safeFileName)
    {
        Span<byte> hashBytes = stackalloc byte[32];
        hasher.GetHashAndReset(hashBytes);
        Span<char> chars = stackalloc char[64];
        for (int i = 0; i < 32; i++)
        {
            byte b = hashBytes[i];
            chars[i * 2] = HexLower[b >> 4];
            chars[i * 2 + 1] = HexLower[b & 0x0F];
        }
        string actualSha = new(chars);
        if (!string.IsNullOrWhiteSpace(expectedSha) && !FixedTimeHexEquals(chars, expectedSha))
        {
            throw new InvalidDataException($"SHA-256 mismatch for '{safeFileName}': expected {expectedSha}, computed {actualSha}.");
        }
        return actualSha;
    }

    private static bool FixedTimeHexEquals(ReadOnlySpan<char> actualLowerHex, ReadOnlySpan<char> expectedHex)
    {
        if (actualLowerHex.Length != expectedHex.Length) return false;
        Span<byte> a = stackalloc byte[64];
        Span<byte> b = stackalloc byte[64];
        for (int i = 0; i < 64; i++)
        {
            a[i] = (byte)actualLowerHex[i];
            char c = expectedHex[i];
            b[i] = (byte)(c is >= 'A' and <= 'F' ? c + 32 : c);
        }
        return CryptographicOperations.FixedTimeEquals(a, b);
    }

    private static string? ReadStr(JsonElement el, string prop) =>
        el.TryGetProperty(prop, out var val) && val.ValueKind == JsonValueKind.String ? val.GetString() : null;

    private static string? NormalizeHex(string? raw) =>
        string.IsNullOrWhiteSpace(raw) ? null : raw.Trim().ToLowerInvariant();
}
