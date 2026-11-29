// @module: Foundation.Launcher.UpdaterContracts
// @purpose: Standard 18 JSON contracts and source-generated NativeAOT serializer context for zero-NuGet Foundation.Launcher self-update checks and staged handoff.
// @depends-on: System, System.Collections.Generic, System.Text.Json, System.Text.Json.Serialization
// @exports: LauncherUpdateOptions, LauncherUpdateCheckResult, LauncherStagedUpdateResult, LauncherStagedHandoffManifest, LauncherUpdaterJsonContext

using System;
using System.Collections.Generic;
using System.Text.Json.Serialization;

namespace Foundation.Launcher;

public sealed record LauncherUpdateOptions
{
    public required string ProductName { get; init; }
    public required string CurrentVersion { get; init; }
    public required string ReleaseFeedUrl { get; init; }
    public required string StagingDirectory { get; init; }
    public string PreferredAssetSuffix { get; init; } = "-Setup.exe";
    public string? ExpectedSha256 { get; init; }
    public bool RequireExpectedSha256 { get; init; }
    public bool RequireAuthenticodeSignature { get; init; }
    public bool AllowLoopbackHttpForTesting { get; init; }
    public bool RequireDiskHeadroomCheck { get; init; } = true;
    public string Channel { get; init; } = "prerelease";
    public IReadOnlyDictionary<string, string>? RequestHeaders { get; init; }
}

public sealed record LauncherUpdateCheckResult(
    [property: JsonPropertyName("currentVersion")] string CurrentVersion,
    [property: JsonPropertyName("latestVersion")] string LatestVersion,
    [property: JsonPropertyName("releaseUrl")] string? ReleaseUrl,
    [property: JsonPropertyName("isUpdateAvailable")] bool IsUpdateAvailable,
    [property: JsonPropertyName("downloadUrl")] string? DownloadUrl,
    [property: JsonPropertyName("expectedFileName")] string? ExpectedFileName,
    [property: JsonPropertyName("expectedSizeBytes")] long? ExpectedSizeBytes,
    [property: JsonPropertyName("expectedSha256")] string? ExpectedSha256,
    [property: JsonPropertyName("releaseNotes")] string? ReleaseNotes);

public sealed record LauncherStagedUpdateResult(
    string StagedFilePath,
    string HandoffManifestPath,
    string VerifiedSha256,
    bool IsSignatureVerified,
    string LatestVersion,
    string? ReleaseUrl,
    IReadOnlyList<string> InstallerLaunchArguments);

public sealed record LauncherStagedHandoffManifest(
    [property: JsonPropertyName("schemaVersion")] int SchemaVersion,
    [property: JsonPropertyName("productName")] string ProductName,
    [property: JsonPropertyName("currentVersion")] string CurrentVersion,
    [property: JsonPropertyName("latestVersion")] string LatestVersion,
    [property: JsonPropertyName("releaseUrl")] string? ReleaseUrl,
    [property: JsonPropertyName("isUpdateAvailable")] bool IsUpdateAvailable,
    [property: JsonPropertyName("stagedUpdatePath")] string StagedUpdatePath,
    [property: JsonPropertyName("sha256Hex")] string Sha256Hex,
    [property: JsonPropertyName("verifiedAtUtc")] string? VerifiedAtUtc,
    [property: JsonPropertyName("createdAtUtc")] string CreatedAtUtc);

[JsonSourceGenerationOptions(
    WriteIndented = true,
    PropertyNameCaseInsensitive = true,
    ReadCommentHandling = System.Text.Json.JsonCommentHandling.Skip,
    AllowTrailingCommas = true)]
[JsonSerializable(typeof(LauncherUpdateCheckResult))]
[JsonSerializable(typeof(LauncherStagedHandoffManifest))]
internal partial class LauncherUpdaterJsonContext : JsonSerializerContext
{
}
