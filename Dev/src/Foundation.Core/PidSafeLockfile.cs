// @module: Foundation.Core.Concurrency
// @purpose: Implements Standard 19 §4 PID-safe JSON lockfiles with (pid, processStartTimeUtc) verification and orphan lock breaking.
// @depends-on: System, System.Diagnostics, System.IO, System.Text.Json
// @exports: PidSafeLockEnvelope, PidSafeLockfile

using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;

namespace Foundation.Core;

/// <summary>
/// Canonical JSON lockfile envelope per Standard 19 §4.
/// </summary>
public sealed record PidSafeLockEnvelope
{
    [JsonPropertyName("schemaVersion")]
    public int SchemaVersion { get; init; } = 1;

    [JsonPropertyName("appId")]
    public required string AppId { get; init; }

    [JsonPropertyName("pid")]
    public required int Pid { get; init; }

    [JsonPropertyName("processStartTimeUtc")]
    public required string ProcessStartTimeUtc { get; init; }

    [JsonPropertyName("hostName")]
    public required string HostName { get; init; }

    [JsonPropertyName("operation")]
    public required string Operation { get; init; }

    [JsonPropertyName("acquiredAtUtc")]
    public required string AcquiredAtUtc { get; init; }

    [JsonPropertyName("heartbeatAtUtc")]
    public required string HeartbeatAtUtc { get; init; }

    [JsonPropertyName("expiresAtUtc")]
    public required string ExpiresAtUtc { get; init; }
}

/// <summary>
/// Manages PID-safe lockfiles (e.g. .hklock / .sllock) that verify both PID and process start time
/// and automatically break stale orphan locks left behind by crashed processes.
/// </summary>
public sealed class PidSafeLockfile : IDisposable
{
    private const string IsoUtcFormat = "yyyy-MM-ddTHH:mm:ss.fffZ";
    private static readonly string s_hostName = Environment.MachineName;
    private static readonly string s_currentProcessStartTimeUtc = ComputeCurrentProcessStartTimeUtcString();
    private static long s_tempSeq;
    private bool _disposed;

    public string LockFilePath { get; }
    public PidSafeLockEnvelope Envelope { get; private set; }

    private PidSafeLockfile(string lockFilePath, PidSafeLockEnvelope envelope)
    {
        LockFilePath = lockFilePath;
        Envelope = envelope;
    }

    public static PidSafeLockfile Acquire(
        string lockFilePath,
        string appId,
        string operation,
        TimeSpan? leaseDuration = null)
    {
        if (!TryAcquire(lockFilePath, appId, operation, out PidSafeLockfile? handle, out PidSafeLockEnvelope? blocking, leaseDuration) || handle is null)
        {
            throw new IOException(
                $"Lockfile '{lockFilePath}' is actively held by live process '{blocking?.AppId}' (PID {blocking?.Pid}, operation '{blocking?.Operation}').");
        }
        return handle;
    }

    public static bool TryAcquire(
        string lockFilePath,
        string appId,
        string operation,
        out PidSafeLockfile? lockHandle,
        out PidSafeLockEnvelope? activeHolder,
        TimeSpan? leaseDuration = null)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(lockFilePath);
        ArgumentException.ThrowIfNullOrWhiteSpace(appId);

        string fullPath = Path.GetFullPath(lockFilePath);
        string? dir = Path.GetDirectoryName(fullPath);
        if (!string.IsNullOrEmpty(dir))
        {
            Directory.CreateDirectory(dir);
        }

        if (IsLockedByLiveProcessCore(fullPath, out activeHolder, out bool fileExisted))
        {
            lockHandle = null;
            return false;
        }

        // If an orphan lock exists on disk from a dead or recycled PID, break it cleanly.
        if (fileExisted)
        {
            try { File.Delete(fullPath); } catch { /* ignore */ }
        }

        DateTime nowUtc = DateTime.UtcNow;
        TimeSpan ttl = leaseDuration ?? TimeSpan.FromMinutes(15);
        string nowStr = nowUtc.ToString(IsoUtcFormat, CultureInfo.InvariantCulture);
        var envelope = new PidSafeLockEnvelope
        {
            SchemaVersion = 1,
            AppId = appId,
            Pid = Environment.ProcessId,
            ProcessStartTimeUtc = s_currentProcessStartTimeUtc,
            HostName = s_hostName,
            Operation = string.IsNullOrWhiteSpace(operation) ? "exclusive-lock" : operation,
            AcquiredAtUtc = nowStr,
            HeartbeatAtUtc = nowStr,
            ExpiresAtUtc = nowUtc.Add(ttl).ToString(IsoUtcFormat, CultureInfo.InvariantCulture)
        };

        WriteEnvelopeAtomically(fullPath, envelope);
        activeHolder = envelope;
        lockHandle = new PidSafeLockfile(fullPath, envelope);
        return true;
    }

    public void RefreshHeartbeat(TimeSpan? leaseDuration = null)
    {
        if (_disposed)
        {
            return;
        }

        DateTime nowUtc = DateTime.UtcNow;
        TimeSpan ttl = leaseDuration ?? TimeSpan.FromMinutes(15);
        Envelope = Envelope with
        {
            HeartbeatAtUtc = nowUtc.ToString(IsoUtcFormat, CultureInfo.InvariantCulture),
            ExpiresAtUtc = nowUtc.Add(ttl).ToString(IsoUtcFormat, CultureInfo.InvariantCulture)
        };
        WriteEnvelopeAtomically(LockFilePath, Envelope);
    }

    /// <summary>
    /// Inspects a lockfile on disk and returns true ONLY if the holding process is still alive with a matching start time
    /// and an unexpired lease.
    /// </summary>
    public static bool IsLockedByLiveProcess(string lockFilePath, out PidSafeLockEnvelope? envelope) =>
        IsLockedByLiveProcessCore(lockFilePath, out envelope, out _);

    private static bool IsLockedByLiveProcessCore(string lockFilePath, out PidSafeLockEnvelope? envelope, out bool fileExisted)
    {
        envelope = null;
        fileExisted = false;
        if (string.IsNullOrWhiteSpace(lockFilePath) || !File.Exists(lockFilePath))
        {
            return false;
        }

        fileExisted = true;
        try
        {
            using var fs = new FileStream(lockFilePath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
            if (fs.Length == 0)
            {
                return false;
            }
            envelope = JsonSerializer.Deserialize(fs, FoundationCoreJsonContext.Default.PidSafeLockEnvelope);
            if (envelope is null || envelope.Pid <= 0)
            {
                return false;
            }

            if (DateTimeOffset.TryParse(envelope.ExpiresAtUtc, CultureInfo.InvariantCulture, DateTimeStyles.RoundtripKind, out DateTimeOffset expiresAt) &&
                expiresAt < DateTimeOffset.UtcNow)
            {
                return false;
            }

            if (!string.Equals(envelope.HostName, s_hostName, StringComparison.OrdinalIgnoreCase))
            {
                // Cross-host network lock is respected until its lease expires.
                return true;
            }

            using Process proc = Process.GetProcessById(envelope.Pid);
            if (proc.HasExited)
            {
                return false;
            }

            if (DateTimeOffset.TryParse(envelope.ProcessStartTimeUtc, CultureInfo.InvariantCulture, DateTimeStyles.RoundtripKind, out DateTimeOffset expectedStart))
            {
                DateTime actualStartUtc = proc.StartTime.ToUniversalTime();
                double driftSeconds = Math.Abs((actualStartUtc - expectedStart.UtcDateTime).TotalSeconds);
                if (driftSeconds > 2.0)
                {
                    return false;
                }
            }

            return true;
        }
        catch (ArgumentException)
        {
            // Process with envelope.Pid is not running.
            return false;
        }
        catch
        {
            return false;
        }
    }

    public static string GetCurrentProcessStartTimeUtcString() => s_currentProcessStartTimeUtc;

    private static string ComputeCurrentProcessStartTimeUtcString()
    {
        try
        {
            using Process current = Process.GetCurrentProcess();
            return current.StartTime.ToUniversalTime().ToString(IsoUtcFormat, CultureInfo.InvariantCulture);
        }
        catch
        {
            return DateTime.UtcNow.ToString(IsoUtcFormat, CultureInfo.InvariantCulture);
        }
    }

    private static void WriteEnvelopeAtomically(string path, PidSafeLockEnvelope envelope)
    {
        string tempPath = $"{path}.{Environment.ProcessId}.{Interlocked.Increment(ref s_tempSeq)}.tmp";
        try
        {
            using (var fs = new FileStream(tempPath, FileMode.Create, FileAccess.Write, FileShare.None, 4096))
            {
                JsonSerializer.Serialize(fs, envelope, FoundationCoreJsonContext.Default.PidSafeLockEnvelope);
            }
            for (int attempt = 1; ; attempt++)
            {
                try
                {
                    File.Move(tempPath, path, overwrite: true);
                    break;
                }
                catch (Exception ex) when ((ex is IOException or UnauthorizedAccessException) && attempt < 5)
                {
                    Thread.Sleep(5 * attempt);
                }
            }
        }
        finally
        {
            if (File.Exists(tempPath))
            {
                try { File.Delete(tempPath); } catch { /* ignore */ }
            }
        }
    }

    public void Dispose()
    {
        if (_disposed)
        {
            return;
        }
        _disposed = true;

        for (int attempt = 0; attempt < 5; attempt++)
        {
            try
            {
                if (!File.Exists(LockFilePath))
                {
                    return;
                }
                File.Delete(LockFilePath);
                return;
            }
            catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
            {
                if (attempt < 4)
                {
                    Thread.Sleep(5);
                }
            }
            catch
            {
                return;
            }
        }

        // If another contender holds an open handle preventing unlink, truncate so the live PID lease is cleared immediately.
        try
        {
            if (File.Exists(LockFilePath))
            {
                using (var fs = new FileStream(LockFilePath, FileMode.Open, FileAccess.Write, FileShare.ReadWrite | FileShare.Delete))
                {
                    fs.SetLength(0);
                    fs.Flush(flushToDisk: true);
                }
                File.Delete(LockFilePath);
            }
        }
        catch
        {
            // Ignore cleanup failure on exit once truncated
        }
    }
}
