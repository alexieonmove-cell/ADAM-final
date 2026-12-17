[CmdletBinding()]
param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8630,
    [switch]$InstallTask
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location -LiteralPath $RepoRoot

if ($InstallTask) {
    $TaskName = "ADAM_V7_Dashboard"
    $ScriptPath = Join-Path $RepoRoot "scripts\start_adam_v7_dashboard.ps1"
    $ActionArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$ScriptPath`""
    $Action = New-ScheduledTaskAction `
        -Execute "powershell.exe" `
        -Argument $ActionArgs `
        -WorkingDirectory $RepoRoot

    $UserId = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }
    $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
    $Settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -MultipleInstances IgnoreNew `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero)
    $Principal = New-ScheduledTaskPrincipal `
        -UserId $UserId `
        -LogonType Interactive `
        -RunLevel Limited

    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $Action `
        -Trigger $Trigger `
        -Settings $Settings `
        -Principal $Principal `
        -Description "Auto-starts ADAM V7 read-only localhost dashboard on 127.0.0.1:8630 at Windows logon." `
        -Force `
        -ErrorAction Stop | Out-Null

    $reg = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    Write-Output ("Installed Scheduled Task '{0}' (State={1}, ExecutionTimeLimit={2})." -f $reg.TaskName, $reg.State, $reg.Settings.ExecutionTimeLimit)
    exit 0
}

$LogsDir = Join-Path $RepoRoot "logs"
if (-not (Test-Path -LiteralPath $LogsDir)) {
    New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
}
$OutLog = Join-Path $LogsDir "dashboard_server.log"
$ErrLog = Join-Path $LogsDir "dashboard_server_err.log"

function Test-PortListening {
    param(
        [string]$HostName,
        [int]$PortNumber,
        [int]$TimeoutMs = 1000
    )
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect($HostName, $PortNumber, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)) {
            return $false
        }
        $client.EndConnect($iar)
        return $true
    }
    catch {
        return $false
    }
    finally {
        $client.Close()
    }
}

$existingDash = Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue |
    Where-Object {
        $_.CommandLine -and
        ($_.CommandLine -match 'dashboard\.server') -and
        ($_.ExecutablePath -like "$RepoRoot*")
    }

if ((Test-PortListening -HostName $BindHost -PortNumber $Port) -or $existingDash) {
    $ts = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
    Write-Output "[$ts] Dashboard already active on ${BindHost}:${Port}; skipping duplicate launch."
    exit 0
}

$PythonW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $PythonW)) {
    $PythonW = Join-Path $RepoRoot ".venv-mt5\Scripts\pythonw.exe"
}
if (-not (Test-Path -LiteralPath $PythonExe)) {
    $PythonExe = Join-Path $RepoRoot ".venv-mt5\Scripts\python.exe"
}
$RunnerExe = if (Test-Path -LiteralPath $PythonW) { $PythonW } else { $PythonExe }
if (-not (Test-Path -LiteralPath $RunnerExe)) {
    throw "No Python interpreter found in .venv or .venv-mt5 under $RepoRoot"
}

$proc = Start-Process `
    -FilePath $RunnerExe `
    -ArgumentList @("-m", "dashboard.server", "--host", $BindHost, "--port", "$Port") `
    -WorkingDirectory $RepoRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput $OutLog `
    -RedirectStandardError $ErrLog `
    -PassThru

$proc.WaitForExit()
exit $proc.ExitCode
