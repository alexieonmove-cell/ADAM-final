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
$desktop = $ws.SpecialFolders("Desktop")
$lnkPath = Join-Path $desktop "ADAM V7 Live Monitor.lnk"

$args = "-NoProfile -ExecutionPolicy Bypass -NoExit -File `"$WatchScript`""
if ($HideNoSetup) {
    $args += " -HideNoSetup"
}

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
Write-Output ("Target: {0} {1}" -f $shortcut.TargetPath, $shortcut.Arguments)
