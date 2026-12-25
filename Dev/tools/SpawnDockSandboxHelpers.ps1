#Requires -Version 5.1
# @module: Foundation.Tools.SpawnDockSandboxHelpers
# @purpose: Shared PowerShell 4-Drive Sandbox (H:\Sandbox -> N:, O:, P:, Q:) + SpawnDock (127.0.0.1:5299) non-headless launch/cleanup helpers.
# @depends-on: Foundation sandbox_ctl.py, SpawnDock daemon (127.0.0.1:5299)
# @exports: Initialize-FoundationSandbox, Restore-FoundationSandboxEnv, Start-SpawnDockApp, Stop-SpawnDockApp, Assert-FoundationSandboxZeroHostDiff

Set-StrictMode -Version Latest

function Initialize-FoundationSandbox {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$AppId,
        [string]$SnapshotName = "",
        [switch]$ForceHive
    )

    $toolsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
    if (-not $toolsDir) { $toolsDir = "D:\Projects\Personal\Foundation\Dev\tools" }
    $sandboxCtl = Join-Path $toolsDir "sandbox_ctl.py"
    if (-not (Test-Path -LiteralPath $sandboxCtl)) {
        throw "Missing Foundation sandbox_ctl.py at '$sandboxCtl'."
    }

    if ([string]::IsNullOrWhiteSpace($SnapshotName)) {
        $SnapshotName = ($AppId.ToLowerInvariant() -replace '[^a-z0-9_-]', '') + "-" + ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())
    }

    $initArgs = @("-B", $sandboxCtl, "init")
    if ($ForceHive) { $initArgs += "--force-hive" }
    $initJson = (& python @initArgs) | Out-String
    if ($LASTEXITCODE -ne 0) {
        throw "sandbox_ctl.py init failed (exit $LASTEXITCODE): $initJson"
    }
    $initObj = $initJson | ConvertFrom-Json

    $snapOut = (& python -B $sandboxCtl snapshot --name $SnapshotName) | Out-String
    if ($LASTEXITCODE -ne 0) {
        throw "sandbox_ctl.py snapshot failed (exit $LASTEXITCODE): $snapOut"
    }

    $mounts = @{}
    foreach ($m in $initObj.sandboxMounts) {
        if ($m.driveRole -and $m.driveMount) {
            $mounts[$m.driveRole] = $m.driveMount
        }
    }

    $dMount = if ($mounts["SANDBOX_D_DRIVE"]) { "$($mounts['SANDBOX_D_DRIVE'])\" } else { Join-Path $initObj.sandboxRoot "D" }
    $cMount = if ($mounts["SANDBOX_C_DRIVE"]) { "$($mounts['SANDBOX_C_DRIVE'])\" } else { Join-Path $initObj.sandboxRoot "C" }
    $profileDir = [string]$initObj.sandboxProfileDir
    $localAppData = Join-Path $profileDir "AppData\Local"
    $roamingAppData = Join-Path $profileDir "AppData\Roaming"
    $sandboxTemp = Join-Path $localAppData "Temp"
    $installDir = Join-Path $dMount ("Programs\" + $AppId)
    $dataDir = Join-Path $installDir "data"
    $logDir = Join-Path $installDir "logs"
    $wv2Dir = Join-Path $localAppData ($AppId + "\wv2")
    $workDir = Join-Path $initObj.sandboxRoot ("runs\" + $AppId + "_work")

    $null = New-Item -ItemType Directory -Path $installDir, $dataDir, $logDir, $wv2Dir, $workDir, $sandboxTemp -Force

    $envKeys = @(
        "FOUNDATION_SANDBOX_ROOT", "FOUNDATION_SANDBOX_PROFILE_DIR",
        "USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP",
        "SANDBOX_C_DRIVE", "SANDBOX_D_DRIVE", "SANDBOX_REMOVABLE_DRIVE", "SANDBOX_DISC_DRIVE",
        "APP_ISOLATED_TEST", "FOUNDATION_SUPPRESS_MODALS"
    )
    $prevEnv = @{}
    foreach ($k in $envKeys) {
        $prevEnv[$k] = [Environment]::GetEnvironmentVariable($k, "Process")
    }

    [Environment]::SetEnvironmentVariable("FOUNDATION_SANDBOX_ROOT", [string]$initObj.sandboxRoot, "Process")
    [Environment]::SetEnvironmentVariable("FOUNDATION_SANDBOX_PROFILE_DIR", $profileDir, "Process")
    [Environment]::SetEnvironmentVariable("USERPROFILE", $profileDir, "Process")
    [Environment]::SetEnvironmentVariable("HOME", $profileDir, "Process")
    [Environment]::SetEnvironmentVariable("LOCALAPPDATA", $localAppData, "Process")
    [Environment]::SetEnvironmentVariable("APPDATA", $roamingAppData, "Process")
    [Environment]::SetEnvironmentVariable("TEMP", $sandboxTemp, "Process")
    [Environment]::SetEnvironmentVariable("TMP", $sandboxTemp, "Process")
    [Environment]::SetEnvironmentVariable("APP_ISOLATED_TEST", "1", "Process")
    [Environment]::SetEnvironmentVariable("FOUNDATION_SUPPRESS_MODALS", "1", "Process")
    foreach ($role in @("SANDBOX_C_DRIVE", "SANDBOX_D_DRIVE", "SANDBOX_REMOVABLE_DRIVE", "SANDBOX_DISC_DRIVE")) {
        if ($mounts[$role]) {
            [Environment]::SetEnvironmentVariable($role, [string]$mounts[$role], "Process")
        }
    }

    return @{
        SandboxRoot    = [string]$initObj.sandboxRoot
        ProfileDir     = $profileDir
        HivePath       = [string]$initObj.registryHivePath
        CDriveRoot     = $cMount
        DDriveRoot     = $dMount
        InstallDir     = $installDir
        DataDir        = $dataDir
        LogDir         = $logDir
        WebViewDataDir = $wv2Dir
        WorkDir        = $workDir
        SnapshotName   = $SnapshotName
        SandboxCtlPath = $sandboxCtl
        PreviousEnv    = $prevEnv
    }
}

function Restore-FoundationSandboxEnv {
    [CmdletBinding()]
    param([Parameter(Mandatory = $true)][hashtable]$SandboxContext)

    if ($SandboxContext.PreviousEnv) {
        foreach ($k in $SandboxContext.PreviousEnv.Keys) {
            [Environment]::SetEnvironmentVariable($k, $SandboxContext.PreviousEnv[$k], "Process")
        }
    }
}

function Get-SpawnDockConnection {
    [CmdletBinding()]
    param()

    $hostLocalAppData = [Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)
    $sdDir = Join-Path $hostLocalAppData "SpawnDock"
    $port = 5299
    $portFile = Join-Path $sdDir "daemon.port"
    if (Test-Path -LiteralPath $portFile) {
        $rawPort = (Get-Content -LiteralPath $portFile -Raw -ErrorAction SilentlyContinue).Trim()
        if ($rawPort -match '^\d+$') { $port = [int]$rawPort }
    }
    $tokFile = Join-Path $sdDir "session.token"
    if (-not (Test-Path -LiteralPath $tokFile)) { return $null }
    $token = (Get-Content -LiteralPath $tokFile -Raw -ErrorAction SilentlyContinue).Trim()
    if ($token.Length -lt 16) { return $null }
    try {
        $h = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/health" -TimeoutSec 2 -ErrorAction Stop
        if ($h.ok -or $h.port) {
            return @{ Port = $port; Token = $token }
        }
    }
    catch {
        Write-Verbose "SpawnDock daemon not reachable on 127.0.0.1:$port ($($_.Exception.Message))"
    }
    return $null
}

function Start-SpawnDockApp {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$Target,
        [string[]]$Arguments = @(),
        [string]$WorkingDirectory = "",
        [string]$Label = "Stage2-App",
        [ValidateSet("nofocus", "minimized", "normal")][string]$WindowMode = "nofocus"
    )

    if ([string]::IsNullOrWhiteSpace($WorkingDirectory)) {
        $WorkingDirectory = Split-Path -Parent $Target
    }

    $conn = Get-SpawnDockConnection
    if ($null -ne $conn) {
        $body = @{
            target     = $Target
            args       = $Arguments
            cwd        = $WorkingDirectory
            label      = $Label
            windowMode = $WindowMode
        } | ConvertTo-Json -Depth 4
        $res = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$($conn.Port)/api/spawn" `
            -Headers @{ Authorization = "Bearer $($conn.Token)" } `
            -ContentType "application/json; charset=utf-8" -Body $body -TimeoutSec 10
        return @{
            Mode    = "spawndock"
            Port    = $conn.Port
            Token   = $conn.Token
            SpawnId = [string]$res.process.spawnId
            Pid     = [int]$res.process.pid
        }
    }

    # Visible non-headless fallback when SpawnDock daemon is offline (never Hidden).
    $proc = Start-Process -FilePath $Target -ArgumentList $Arguments -WorkingDirectory $WorkingDirectory -PassThru
    return @{
        Mode    = "process_visible"
        Process = $proc
        Pid     = $proc.Id
    }
}

function Stop-SpawnDockApp {
    [CmdletBinding()]
    param([hashtable]$Handle)

    if ($null -eq $Handle) { return }
    if ($Handle.Mode -eq "spawndock" -and $Handle.SpawnId) {
        try {
            $body = @{ id = $Handle.SpawnId } | ConvertTo-Json
            Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$($Handle.Port)/api/kill" `
                -Headers @{ Authorization = "Bearer $($Handle.Token)" } `
                -ContentType "application/json; charset=utf-8" -Body $body -TimeoutSec 5 | Out-Null
        }
        catch {
            Write-Verbose "SpawnDock kill skipped for $($Handle.SpawnId): $($_.Exception.Message)"
        }
    }
    elseif ($Handle.Process) {
        $p = $Handle.Process
        if (-not $p.HasExited) {
            try { $p.Kill() } catch { Write-Verbose "Process kill skipped: $($_.Exception.Message)" }
        }
    }
}

function Assert-FoundationSandboxZeroHostDiff {
    [CmdletBinding()]
    param([Parameter(Mandatory = $true)][hashtable]$SandboxContext)

    $diffJson = (& python -B $SandboxContext.SandboxCtlPath diff-host --name $SandboxContext.SnapshotName --fail-on-diff) | Out-String
    $ec = $LASTEXITCODE
    if ($ec -ne 0) {
        throw "Host mutation detected during Stage 2 E2E (exit=$ec): $diffJson"
    }
    $diffObj = $diffJson | ConvertFrom-Json
    if ([int]$diffObj.hostDiffCount -ne 0) {
        throw "Expected hostDiffCount=0, got $($diffObj.hostDiffCount): $diffJson"
    }
    return $diffObj
}
