// @module: Foundation.Launcher.UpdaterSecurity
// @purpose: Standard 41 HTTPS/SSRF/DNS/disk guards, production-root protection, and WinVerifyTrust Authenticode check with zero external NuGet dependencies.
// @depends-on: System, System.IO, System.Net, System.Net.Http, System.Net.Sockets, System.Runtime.InteropServices, System.Security.Authentication, System.Threading
// @exports: LauncherUpdateSecurity

using System;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Security.Authentication;
using System.Threading;
using System.Threading.Tasks;

namespace Foundation.Launcher;

internal static class LauncherUpdateSecurity
{
    internal const int MaxJsonBytes = 10 * 1024 * 1024;
    internal const int MaxRedirectHops = 5;
    internal const long MinimumFreeHeadroomBytes = 512L * 1024L * 1024L;
    private static readonly TimeSpan ConnectTimeout = TimeSpan.FromSeconds(10);
    internal static readonly TimeSpan ReadStallTimeout = TimeSpan.FromSeconds(30);

    public static void ValidateRemoteUri(Uri uri, bool allowLoopbackHttp)
    {
        ArgumentNullException.ThrowIfNull(uri);
        if (!uri.IsAbsoluteUri) throw new InvalidOperationException($"Update URI must be absolute: '{uri}'.");
        if (!string.IsNullOrEmpty(uri.UserInfo)) throw new InvalidOperationException("UserInfo credentials in update URI are prohibited.");

        bool isHttps = uri.Scheme.Equals(Uri.UriSchemeHttps, StringComparison.OrdinalIgnoreCase);
        bool isLoopbackHost = IsLoopbackHost(uri.Host);
        if (!isHttps && !(allowLoopbackHttp && uri.Scheme.Equals(Uri.UriSchemeHttp, StringComparison.OrdinalIgnoreCase) && isLoopbackHost))
        {
            throw new InvalidOperationException($"Update URI must use HTTPS (got '{uri.Scheme}://{uri.Host}').");
        }

        if (isLoopbackHost)
        {
            if (!allowLoopbackHttp) throw new InvalidOperationException($"Loopback update host '{uri.Host}' is blocked outside tests.");
            return;
        }

        ReadOnlySpan<char> host = uri.Host.AsSpan().Trim();
        if (host.Equals("metadata.google.internal", StringComparison.OrdinalIgnoreCase) ||
            host.Equals("metadata", StringComparison.OrdinalIgnoreCase) ||
            host.Equals("169.254.169.254", StringComparison.Ordinal) ||
            host.Equals("fd00:ec2::254", StringComparison.OrdinalIgnoreCase))
        {
            throw new InvalidOperationException($"Blocked cloud metadata host '{uri.Host}'.");
        }

        if (IPAddress.TryParse(host, out IPAddress? ip) && IsBlockedNonPublicIp(ip))
        {
            throw new InvalidOperationException($"Blocked private/link-local update IP '{ip}'.");
        }
    }

    public static HttpClient CreateHttpClient(HttpMessageHandler? customHandler, bool allowLoopbackHttp)
    {
        if (customHandler is not null)
        {
            return new HttpClient(customHandler, disposeHandler: false) { Timeout = TimeSpan.FromSeconds(120) };
        }

        var handler = new SocketsHttpHandler
        {
            AllowAutoRedirect = false,
            ConnectTimeout = ConnectTimeout,
            SslOptions = new System.Net.Security.SslClientAuthenticationOptions
            {
                EnabledSslProtocols = SslProtocols.Tls12 | SslProtocols.Tls13
            },
            ConnectCallback = async (ctx, ct) =>
            {
                if (!allowLoopbackHttp || !IsLoopbackHost(ctx.DnsEndPoint.Host))
                {
                    IPAddress[] resolved = await Dns.GetHostAddressesAsync(ctx.DnsEndPoint.Host, ct).ConfigureAwait(false);
                    foreach (IPAddress addr in resolved)
                    {
                        if (IsBlockedNonPublicIp(addr))
                        {
                            throw new InvalidOperationException($"DNS resolved '{ctx.DnsEndPoint.Host}' to blocked IP '{addr}'.");
                        }
                    }
                }
                var sock = new Socket(SocketType.Stream, ProtocolType.Tcp) { NoDelay = true };
                try
                {
                    await sock.ConnectAsync(ctx.DnsEndPoint, ct).ConfigureAwait(false);
                    return new NetworkStream(sock, ownsSocket: true);
                }
                catch
                {
                    sock.Dispose();
                    throw;
                }
            }
        };
        return new HttpClient(handler, disposeHandler: true) { Timeout = TimeSpan.FromSeconds(120) };
    }

    public static void AssertSafeStagingDirectory(string stagingDirectory)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(stagingDirectory);
        string full = Path.GetFullPath(stagingDirectory).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        string localPrograms = Path.GetFullPath(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs"));
        string pf = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);
        string pfx86 = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86);
        string winDir = Environment.GetFolderPath(Environment.SpecialFolder.Windows);

        if (IsEqualOrDescendant(full, localPrograms) ||
            (!string.IsNullOrEmpty(pf) && IsEqualOrDescendant(full, pf)) ||
            (!string.IsNullOrEmpty(pfx86) && IsEqualOrDescendant(full, pfx86)) ||
            (!string.IsNullOrEmpty(winDir) && IsEqualOrDescendant(full, winDir)) ||
            IsCanonicalDriveProgramsRoot(full))
        {
            throw new InvalidOperationException($"Refusing to stage launcher updates inside live installation/system directory '{full}'.");
        }
    }

    public static void AssertDiskHeadroom(string stagingDirectory, long expectedBytes)
    {
        if (expectedBytes <= 0) return;
        string full = Path.GetFullPath(stagingDirectory);
        string? root = Path.GetPathRoot(full);
        if (string.IsNullOrEmpty(root)) return;
        var drive = new DriveInfo(root);
        long required = (long)Math.Ceiling(expectedBytes * 1.10) + MinimumFreeHeadroomBytes;
        if (drive.AvailableFreeSpace < required)
        {
            throw new IOException($"Insufficient free disk space on '{root}': need {required} bytes, available {drive.AvailableFreeSpace} bytes.");
        }
    }

    public static bool VerifyAuthenticodeSignature(string filePath)
    {
        if (!OperatingSystem.IsWindows() || string.IsNullOrWhiteSpace(filePath) || !File.Exists(filePath))
        {
            return false;
        }

        var fileInfo = new WINTRUST_FILE_INFO
        {
            cbStruct = (uint)Marshal.SizeOf<WINTRUST_FILE_INFO>(),
            pcwszFilePath = Path.GetFullPath(filePath),
            hFile = IntPtr.Zero,
            pgKnownSubject = IntPtr.Zero
        };
        IntPtr filePtr = Marshal.AllocCoTaskMem(Marshal.SizeOf<WINTRUST_FILE_INFO>());
        try
        {
            Marshal.StructureToPtr(fileInfo, filePtr, fDeleteOld: false);
            var data = new WINTRUST_DATA
            {
                cbStruct = (uint)Marshal.SizeOf<WINTRUST_DATA>(),
                dwUIChoice = 2, // WTD_UI_NONE
                fdwRevocationChecks = 0, // WTD_REVOKE_NONE
                dwUnionChoice = 1, // WTD_CHOICE_FILE
                pInfoStruct = filePtr,
                dwStateAction = 1 // WTD_STATEACTION_VERIFY
            };
            Guid action = new("00AAC56B-CD44-11D0-8CC2-00C04FC295EE");
            int result = WinVerifyTrust(IntPtr.Zero, ref action, ref data);
            data.dwStateAction = 2; // WTD_STATEACTION_CLOSE
            _ = WinVerifyTrust(IntPtr.Zero, ref action, ref data);
            return result == 0;
        }
        finally
        {
            Marshal.DestroyStructure<WINTRUST_FILE_INFO>(filePtr);
            Marshal.FreeCoTaskMem(filePtr);
        }
    }

    private static bool IsLoopbackHost(string host) =>
        host.Equals("127.0.0.1", StringComparison.OrdinalIgnoreCase) ||
        host.Equals("::1", StringComparison.OrdinalIgnoreCase) ||
        host.Equals("localhost", StringComparison.OrdinalIgnoreCase);

    private static bool IsBlockedNonPublicIp(IPAddress ip)
    {
        if (ip.IsIPv4MappedToIPv6) ip = ip.MapToIPv4();
        if (IPAddress.IsLoopback(ip)) return true;
        Span<byte> b = stackalloc byte[16];
        if (!ip.TryWriteBytes(b, out int len)) return false;
        if (ip.AddressFamily == AddressFamily.InterNetwork && len == 4)
        {
            return b[0] == 10 || b[0] == 127 || b[0] == 0 ||
                   (b[0] == 169 && b[1] == 254) ||
                   (b[0] == 172 && b[1] >= 16 && b[1] <= 31) ||
                   (b[0] == 192 && b[1] == 168);
        }
        if (ip.AddressFamily == AddressFamily.InterNetworkV6 && len == 16)
        {
            return (b[0] & 0xFE) == 0xFC || (b[0] == 0xFE && (b[1] & 0xC0) == 0x80);
        }
        return false;
    }

    private static bool IsEqualOrDescendant(string path, string root)
    {
        string normRoot = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        if (path.Equals(normRoot, StringComparison.OrdinalIgnoreCase)) return true;
        return path.Length > normRoot.Length &&
               path.StartsWith(normRoot, StringComparison.OrdinalIgnoreCase) &&
               (path[normRoot.Length] == Path.DirectorySeparatorChar || path[normRoot.Length] == Path.AltDirectorySeparatorChar);
    }

    private static bool IsCanonicalDriveProgramsRoot(string fullPath)
    {
        ReadOnlySpan<char> span = fullPath.AsSpan();
        int idx = 0;
        while (idx < span.Length && (span[idx] == Path.DirectorySeparatorChar || span[idx] == Path.AltDirectorySeparatorChar)) idx++;
        while (idx < span.Length && span[idx] != Path.DirectorySeparatorChar && span[idx] != Path.AltDirectorySeparatorChar) idx++;
        while (idx < span.Length && (span[idx] == Path.DirectorySeparatorChar || span[idx] == Path.AltDirectorySeparatorChar)) idx++;
        if (idx >= span.Length) return false;
        int start = idx;
        while (idx < span.Length && span[idx] != Path.DirectorySeparatorChar && span[idx] != Path.AltDirectorySeparatorChar) idx++;
        return span[start..idx].Equals("Programs", StringComparison.OrdinalIgnoreCase);
    }

    [DllImport("wintrust.dll", ExactSpelling = true, SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern int WinVerifyTrust(IntPtr hwnd, [MarshalAs(UnmanagedType.LPStruct)] ref Guid pgActionID, ref WINTRUST_DATA pWVTData);

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct WINTRUST_FILE_INFO
    {
        public uint cbStruct;
        [MarshalAs(UnmanagedType.LPWStr)] public string pcwszFilePath;
        public IntPtr hFile;
        public IntPtr pgKnownSubject;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct WINTRUST_DATA
    {
        public uint cbStruct;
        public IntPtr pPolicyCallbackData;
        public IntPtr pSIPClientData;
        public uint dwUIChoice;
        public uint fdwRevocationChecks;
        public uint dwUnionChoice;
        public IntPtr pInfoStruct;
        public uint dwStateAction;
        public IntPtr hWVTStateData;
        public IntPtr pwszURLReference;
        public uint dwProvFlags;
        public uint dwUIContext;
        public IntPtr pSignatureSettings;
    }
}
