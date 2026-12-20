[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Once,
    [int]$MaxWaitSeconds = 180
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location -LiteralPath $RepoRoot

$LogsDir = Join-Path $RepoRoot "logs"
$StateDir = Join-Path $RepoRoot "state"
if (-not (Test-Path -LiteralPath $LogsDir)) {
    New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
}
if (-not (Test-Path -LiteralPath $StateDir)) {
    New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
}

$ConsoleLog = Join-Path $LogsDir "runner_console.log"
$PythonExe = Join-Path $RepoRoot ".venv-mt5\Scripts\python.exe"

function Write-RunnerLog {
    param([string]$Message)
    $ts = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
    $line = "[$ts] $Message"
    Add-Content -LiteralPath $ConsoleLog -Value $line -Encoding UTF8
    Write-Output $line
}

function Test-TcpPortReady {
    param(
        [string]$HostName,
        [int]$Port = 443,
        [int]$TimeoutMs = 3000
    )
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect($HostName, $Port, $null, $null)
        $connected = $iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)
        if (-not $connected) {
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

function Get-ConfiguredMt5Path {
    $envPath = Join-Path $RepoRoot ".env"
    if (Test-Path -LiteralPath $envPath) {
        foreach ($rawLine in Get-Content -LiteralPath $envPath -Encoding UTF8) {
            $line = $rawLine.Trim()
            if ($line -and -not $line.StartsWith("#") -and $line -match '^MT5_PATH\s*=\s*(.+)$') {
                $val = $Matches[1].Trim().Trim('"').Trim("'")
                if ($val -and (Test-Path -LiteralPath $val)) {
                    return $val
                }
            }
        }
    }
    $defaultMt5 = "C:\Program Files\MetaTrader 5\terminal64.exe"
    if (Test-Path -LiteralPath $defaultMt5) {
        return $defaultMt5
    }
    return $null
}

function Get-OandaHost {
    $envPath = Join-Path $RepoRoot ".env"
    $oandaEnv = "practice"
    if (Test-Path -LiteralPath $envPath) {
        foreach ($rawLine in Get-Content -LiteralPath $envPath -Encoding UTF8) {
            $line = $rawLine.Trim()
            if ($line -and -not $line.StartsWith("#") -and $line -match '^OANDA_ENV\s*=\s*(.+)$') {
                $val = $Matches[1].Trim().Trim('"').Trim("'").ToLowerInvariant()
                if ($val -eq "live") {
                    $oandaEnv = "live"
                }
            }
        }
    }
    if ($oandaEnv -eq "live") {
        return "api-fxtrade.oanda.com"
    }
    return "api-fxpractice.oanda.com"
}

if (-not (Test-Path -LiteralPath $PythonExe)) {
    Write-RunnerLog "ERROR: MT5 Python runtime not found at $PythonExe"
    exit 1
}

$OandaHost = Get-OandaHost
$Mt5Exe = Get-ConfiguredMt5Path

$existingMt5 = Get-Process -Name "terminal64" -ErrorAction SilentlyContinue
if (-not $existingMt5 -and $Mt5Exe) {
    Write-RunnerLog "Starting MT5 terminal from $Mt5Exe..."
    Start-Process -FilePath $Mt5Exe | Out-Null
    Start-Sleep -Seconds 5
}

Write-RunnerLog "Waiting for network (${OandaHost}:443) and MT5 terminal IPC readiness..."
$deadline = [DateTime]::UtcNow.AddSeconds($MaxWaitSeconds)
$netReady = $false
$mt5Ready = $false

while ([DateTime]::UtcNow -lt $deadline) {
    if (-not $netReady) {
        $netReady = Test-TcpPortReady -HostName $OandaHost -Port 443 -TimeoutMs 3000
    }
    if (-not $mt5Ready) {
        $probeOut = & $PythonExe -c "import MetaTrader5 as mt5; ok = bool(mt5.initialize()); term = mt5.terminal_info() if ok else None; acct = mt5.account_info() if ok else None; mt5.shutdown(); print(1 if (ok and term and acct) else 0)" 2>$null
        if ($LASTEXITCODE -eq 0 -and ($probeOut -join "").Trim() -eq "1") {
            $mt5Ready = $true
        }
    }
    if ($netReady -and $mt5Ready) {
        break
    }
    Start-Sleep -Seconds 5
}

if (-not $netReady) {
    Write-RunnerLog "ERROR: Timed out waiting for network reachability to ${OandaHost}:443."
    exit 1
}
if (-not $mt5Ready) {
    Write-RunnerLog "ERROR: Timed out waiting for MT5 terminal IPC readiness."
    exit 1
}

$RunnerArgs = @(
    "-u",
    "-m", "execution.runner",
    "--mode", "both",
    "--pairs", "major12",
    "--align-to-bar-close",
    "--pair-delay-seconds", "0.5",
    "--scalp-interval-seconds", "120",
    "--swing-interval-seconds", "300",
    "--mode-stagger-seconds", "15"
)
if ($DryRun) {
    $RunnerArgs += "--dry-run"
}
if ($Once) {
    $RunnerArgs += "--once"
}

Write-RunnerLog ("Launching ADAM V7 runner: {0} {1}" -f $PythonExe, ($RunnerArgs -join " "))

$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"
$env:PYTHONIOENCODING = "utf-8"
try {
    & $PythonExe @RunnerArgs 2>&1 | ForEach-Object {
        $lineText = "$_"
        if ($lineText -match '^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\]') {
            $formatted = $lineText
        }
        else {
            $ts = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
            $formatted = "[$ts] $lineText"
        }
        Add-Content -LiteralPath $ConsoleLog -Value $formatted -Encoding UTF8
        Write-Output $formatted
    }
    $exitCode = $LASTEXITCODE
}
finally {
    $ErrorActionPreference = $prevEap
}

Write-RunnerLog "ADAM V7 runner exited with code $exitCode."
exit $exitCode
