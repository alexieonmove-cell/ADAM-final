[CmdletBinding()]
param(
    [switch]$HideNoSetup
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$WatchScript = Join-Path $RepoRoot "scripts\watch_adam_v7.ps1"
if (-not (Test-Path -LiteralPath $WatchScript)) {
    throw "Monitor script not found at $WatchScript"
}

$ws = New-Object -ComObject WScript.Shell
$candidates = @(
    [Environment]::GetFolderPath("Desktop"),
    $ws.SpecialFolders("Desktop"),
    (Join-Path $env:USERPROFILE "Desktop")
)
$seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
$desktopDirs = New-Object 'System.Collections.Generic.List[string]'
foreach ($dir in $candidates) {
    if ($dir -and (Test-Path -LiteralPath $dir)) {
        $norm = (Get-Item -LiteralPath $dir).FullName.TrimEnd('\')
        if ($seen.Add($norm)) {
            $desktopDirs.Add($norm)
        }
    }
}
if ($desktopDirs.Count -eq 0) {
    throw "Could not resolve any Desktop directory."
}

$args = "-NoProfile -ExecutionPolicy Bypass -NoExit -File `"$WatchScript`""
if ($HideNoSetup) {
    $args += " -HideNoSetup"
}

foreach ($desktop in $desktopDirs) {
    $lnkPath = Join-Path $desktop "ADAM V7 Live Monitor.lnk"
    $shortcut = $ws.CreateShortcut($lnkPath)
    $shortcut.TargetPath = "powershell.exe"
    $shortcut.Arguments = $args
    $shortcut.WorkingDirectory = $RepoRoot
    $shortcut.Description = "Read-only ADAM V7 Live Event & Rejection Monitor"
    $shortcut.Save()

    if (-not (Test-Path -LiteralPath $lnkPath)) {
        throw "Failed to create Desktop shortcut at $lnkPath"
    }
    Write-Output ("Created Desktop shortcut: {0}" -f $lnkPath)
}
Write-Output ("Target: powershell.exe {0}" -f $args)
