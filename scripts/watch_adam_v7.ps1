[CmdletBinding()]
param(
    [switch]$HideNoSetup,
    [switch]$Snapshot,
    [int]$Tail = 40
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$LockPath = Join-Path $RepoRoot "state\runner.lock"
$KillSwitchPath = Join-Path $RepoRoot "state\KILL_SWITCH"
$JournalPath = Join-Path $RepoRoot "logs\live_events.jsonl"
$ConsoleLogPath = Join-Path $RepoRoot "logs\runner_console.log"

function Format-IstTime {
    param([string]$IsoUtc)
    if (-not $IsoUtc) { return "--:--:--" }
    try {
        $dto = [DateTimeOffset]::Parse($IsoUtc, [System.Globalization.CultureInfo]::InvariantCulture)
        return $dto.ToLocalTime().ToString("HH:mm:ss")
    }
    catch {
        return "--:--:--"
    }
}

function ConvertFrom-JsonSafe {
    param([string]$Line)
    if (-not $Line -or -not $Line.Trim()) { return $null }
    try {
        return ($Line | ConvertFrom-Json)
    }
    catch {
        return $null
    }
}

function Get-RunnerBannerState {
    $lockPid = $null
    $startedUtc = $null
    $pidAlive = $false

    if (Test-Path -LiteralPath $LockPath) {
        try {
            $lockObj = Get-Content -LiteralPath $LockPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($lockObj -and $lockObj.pid) {
                $lockPid = [int]$lockObj.pid
                $startedUtc = [string]$lockObj.started_at_utc
                $proc = Get-Process -Id $lockPid -ErrorAction SilentlyContinue
                if ($proc -and ($proc.ProcessName -match 'python')) {
                    $pidAlive = $true
                }
            }
        }
        catch {
            # Ignore unreadable lockfile in read-only monitor
        }
    }

    $taskState = "UNKNOWN"
    try {
        $t = Get-ScheduledTask -TaskName "ADAM_V7_Runner" -ErrorAction SilentlyContinue
        if ($t) { $taskState = [string]$t.State }
    }
    catch {
        $taskState = "UNKNOWN"
    }

    $killActive = Test-Path -LiteralPath $KillSwitchPath
    return [PSCustomObject]@{
        Pid        = $lockPid
        PidAlive   = $pidAlive
        StartedUtc = $startedUtc
        TaskState  = $taskState
        KillSwitch = $killActive
    }
}

function Get-StartupTally {
    param([string]$Path)

    $tally = [ordered]@{
        StartupUtc            = $null
        Mt5Login              = "--"
        Equity                = $null
        UtcDay                = "--"
        BarEval               = 0
        OrderPlan             = 0
        NoSetup               = 0
        ScoreBelowThreshold   = 0
        SpikeBar              = 0
        OrderExecPlaced       = 0
        OrderExecRejected     = 0
        RiskReject            = 0
        LifecycleAction       = 0
        LimitCancels          = 0
        LimitCancelByReason   = [ordered]@{
            "LIMIT_T1_RUNAWAY"  = 0
            "LIMIT_VA_UNFROZEN" = 0
            "LIMIT_TTL_EXPIRED" = 0
        }
        StaleFeed             = 0
        ErrorCount            = 0
        AccountMismatchPaused = 0
        TradingDisabledPaused = 0
        RejectReasons         = @{}
        RejectPairs           = @{}
    }

    if (-not (Test-Path -LiteralPath $Path)) {
        return [PSCustomObject]$tally
    }

    $rawLines = Get-Content -LiteralPath $Path -Encoding UTF8
    $events = New-Object System.Collections.Generic.List[object]
    $lastStartupIdx = 0
    $idx = 0
    foreach ($ln in $rawLines) {
        $obj = ConvertFrom-JsonSafe -Line $ln
        if ($null -eq $obj) { continue }
        $events.Add($obj)
        if ($obj.event -eq "STARTUP") {
            $lastStartupIdx = $idx
        }
        $idx++
    }

    if ($events.Count -eq 0) {
        return [PSCustomObject]$tally
    }

    for ($i = $lastStartupIdx; $i -lt $events.Count; $i++) {
        $ev = $events[$i]
        $evName = [string]$ev.event
        $det = $ev.details
        $pair = if ($ev.pair) { [string]$ev.pair } else { "SYSTEM" }

        switch ($evName) {
            "STARTUP" {
                $tally.StartupUtc = [string]$ev.ts_utc
                if ($det) {
                    if ($det.mt5_login) { $tally.Mt5Login = [string]$det.mt5_login }
                    if ($null -ne $det.equity) { $tally.Equity = [double]$det.equity }
                    if ($det.utc_day) { $tally.UtcDay = [string]$det.utc_day }
                }
            }
            "BAR_EVAL" {
                $tally.BarEval++
                $dk = if ($det -and $det.decision_kind) { [string]$det.decision_kind } else { "" }
                $rsn = if ($det -and $det.reason) { [string]$det.reason } else { "" }
                if ($dk -eq "ORDER_PLAN") {
                    $tally.OrderPlan++
                }
                elseif ($rsn -eq "NO_SETUP") {
                    $tally.NoSetup++
                }
                elseif ($rsn -eq "SCORE_BELOW_THRESHOLD") {
                    $tally.ScoreBelowThreshold++
                }
                elseif ($rsn -eq "SPIKE_BAR") {
                    $tally.SpikeBar++
                }
            }
            "ORDER_EXEC" {
                $st = if ($det -and $det.status) { ([string]$det.status).ToUpperInvariant() } else { "" }
                if ($st -eq "REJECTED") {
                    $tally.OrderExecRejected++
                    $rsn = if ($det -and $det.reason) { [string]$det.reason } else { "ORDER_EXEC_REJECTED" }
                    if (-not $tally.RejectReasons.ContainsKey($rsn)) { $tally.RejectReasons[$rsn] = 0 }
                    $tally.RejectReasons[$rsn]++
                    if (-not $tally.RejectPairs.ContainsKey($rsn)) { $tally.RejectPairs[$rsn] = New-Object System.Collections.Generic.HashSet[string] }
                    [void]$tally.RejectPairs[$rsn].Add($pair)
                }
                else {
                    $tally.OrderExecPlaced++
                }
            }
            "RISK_REJECT" {
                $tally.RiskReject++
                $rsn = if ($det -and $det.reason) { [string]$det.reason } else { "RISK_REJECT" }
                if (-not $tally.RejectReasons.ContainsKey($rsn)) { $tally.RejectReasons[$rsn] = 0 }
                $tally.RejectReasons[$rsn]++
                if (-not $tally.RejectPairs.ContainsKey($rsn)) { $tally.RejectPairs[$rsn] = New-Object System.Collections.Generic.HashSet[string] }
                [void]$tally.RejectPairs[$rsn].Add($pair)
            }
            "LIFECYCLE_ACTION" {
                $tally.LifecycleAction++
                $lcRsn = if ($det -and $det.reason) { ([string]$det.reason).ToUpperInvariant() } else { "LIFECYCLE" }
                $lcAct = if ($det -and $det.action) { ([string]$det.action).ToUpperInvariant() } else { "" }
                if ($lcRsn -in @("LIMIT_T1_RUNAWAY", "LIMIT_VA_UNFROZEN", "LIMIT_TTL_EXPIRED") -or $lcAct -match "CANCEL" -or $lcRsn -match "LIMIT") {
                    $tally.LimitCancels++
                    if (-not $tally.LimitCancelByReason.Contains($lcRsn)) { $tally.LimitCancelByReason[$lcRsn] = 0 }
                    $tally.LimitCancelByReason[$lcRsn]++
                }
            }
            "STALE_FEED" { $tally.StaleFeed++ }
            "ERROR" { $tally.ErrorCount++ }
            "ACCOUNT_MISMATCH_PAUSED" { $tally.AccountMismatchPaused++ }
            "TRADING_DISABLED_PAUSED" { $tally.TradingDisabledPaused++ }
        }
    }

    return [PSCustomObject]$tally
}

function Format-EventLine {
    param(
        [object]$Ev,
        [switch]$SkipNoSetup
    )

    if ($null -eq $Ev) { return $null }
    $evName = ([string]$Ev.event).ToUpperInvariant()
    $det = $Ev.details
    $pair = if ($Ev.pair) { [string]$Ev.pair } else { "SYSTEM" }
    $mode = if ($Ev.mode) { [string]$Ev.mode } else { "-" }
    $ist = Format-IstTime -IsoUtc ([string]$Ev.ts_utc)

    $reason = ""
    $scoreTxt = "--"
    $detailTxt = ""
    $color = "Gray"

    if ($evName -eq "BAR_EVAL") {
        $dk = if ($det -and $det.decision_kind) { ([string]$det.decision_kind).ToUpperInvariant() } else { "REJECT" }
        $rsn = if ($det -and $det.reason) { [string]$det.reason } else { $dk }
        if ($SkipNoSetup -and $rsn -eq "NO_SETUP") {
            return $null
        }
        if ($det -and $null -ne $det.score_total) {
            $scoreTxt = ("{0:0.0}" -f [double]$det.score_total)
        }
        if ($dk -eq "ORDER_PLAN") {
            $reason = "ORDER_PLAN"
            $setup = if ($det.setup) { [string]$det.setup } else { "" }
            $side = if ($det.side) { [string]$det.side } else { "" }
            $edge = if ($det.edge) { [string]$det.edge } else { "" }
            $detailTxt = "$side $setup @ $edge"
            $color = "Green"
        }
        elseif ($rsn -eq "NO_SETUP") {
            $reason = "NO_SETUP"
            $frozenTxt = if ($det -and $det.is_frozen) { "frozen" } else { "dev" }
            $detailTxt = "va=$frozenTxt"
            $color = "DarkGray"
        }
        else {
            $reason = $rsn
            $frozenTxt = if ($det -and $det.is_frozen) { "frozen" } else { "dev" }
            $detailTxt = "va=$frozenTxt"
            $color = "Gray"
        }
    }
    elseif ($evName -eq "ORDER_EXEC") {
        $st = if ($det -and $det.status) { ([string]$det.status).ToUpperInvariant() } else { "UNKNOWN" }
        if ($det -and $null -ne $det.score_total) {
            $scoreTxt = ("{0:0.0}" -f [double]$det.score_total)
        }
        if ($st -eq "REJECTED") {
            $reason = if ($det -and $det.reason) { [string]$det.reason } else { "REJECTED" }
            $detailTxt = "status=REJECTED entry=$($det.entry)"
            $color = "Yellow"
        }
        else {
            $reason = $st
            $detailTxt = "$($det.side) $($det.order_type) @ $($det.entry) SL=$($det.stop) T1=$($det.t1) T2=$($det.t2)"
            $color = "Green"
        }
    }
    elseif ($evName -eq "RISK_REJECT") {
        $reason = if ($det -and $det.reason) { [string]$det.reason } else { "RISK_REJECT" }
        if ($det -and $null -ne $det.score_total) {
            $scoreTxt = ("{0:0.0}" -f [double]$det.score_total)
        }
        $detailTxt = if ($det -and $det.idea_id) { "idea=$($det.idea_id)" } elseif ($Ev.idea_id) { "idea=$($Ev.idea_id)" } else { "blocked" }
        if ($det -and $null -ne $det.mt5_spread) {
            $sprRounded = [math]::Round([double]$det.mt5_spread, 5)
            $detailTxt = "$detailTxt spread=$sprRounded"
        }
        $color = "Yellow"
    }
    elseif ($evName -eq "LIFECYCLE_ACTION") {
        $reason = if ($det -and $det.reason) { [string]$det.reason } else { "LIFECYCLE" }
        $action = if ($det -and $det.action) { [string]$det.action } else { "" }
        $detailTxt = "$action status=$($det.status)"
        $color = "Yellow"
    }
    elseif ($evName -eq "RECONCILE") {
        $reason = "RECONCILE"
        $detailTxt = "filled=$($det.limits_filled) closed_ext=$($det.closed_external) t1_off=$($det.t1_closed_offline)"
        $color = "Yellow"
    }
    elseif ($evName -in @("ERROR", "STALE_FEED", "ACCOUNT_MISMATCH_PAUSED", "TRADING_DISABLED_PAUSED", "KILL_SWITCH")) {
        $reason = if ($det -and $det.error) { [string]$det.error } elseif ($det -and $det.reason) { [string]$det.reason } else { $evName }
        $msg = if ($det -and $det.message) { [string]$det.message } elseif ($det -and $det.latest_bar_close_utc) { "latest=$($det.latest_bar_close_utc)" } else { "" }
        $detailTxt = $msg
        $color = "Red"
    }
    elseif ($evName -in @("SWEEP_TICK")) {
        $outcome = if ($det -and $det.outcome) { [string]$det.outcome } else { "SCAN" }
        $rsnUpper = if ($det -and $det.reason) { ([string]$det.reason).ToUpperInvariant() } else { "" }
        if ($SkipNoSetup -and ($rsnUpper -eq "NO_SETUP" -or $rsnUpper -eq "ALREADY_EVALUATED")) {
            return $null
        }
        $reason = $rsnUpper
        if (-not $reason) { $reason = "SWEEP_TICK" }
        $barHhmm = if ($det -and $det.bar_hhmm) { [string]$det.bar_hhmm } else { "" }
        $detailTxt = "bar=$barHhmm -> $outcome"
        $color = "DarkGray"
    }
    elseif ($evName -eq "SWEEP_DONE") {
        $reason = "SWEEP_DONE"
        $nextTxt = ""
        if ($det -and $det.next_in_seconds) {
            $nextParts = @()
            foreach ($mKey in @("scalp", "swing")) {
                if ($null -ne $det.next_in_seconds.$mKey) {
                    $nextParts += "next $mKey in $($det.next_in_seconds.$mKey)s"
                }
            }
            if ($nextParts.Count -gt 0) { $nextTxt = " | " + ($nextParts -join ", ") }
        }
        $detailTxt = "eval=$($det.evaluated) ord=$($det.orders) rej=$($det.rejects)$nextTxt"
        $color = "Cyan"
    }
    elseif ($evName -in @("STARTUP", "WAKE_RECOVERY")) {
        $reason = $evName
        if ($evName -eq "STARTUP" -and $det) {
            $detailTxt = "login=$($det.mt5_login) eq=$($det.equity) pairs=$($det.pairs.Count)"
        }
        else {
            $detailTxt = if ($det -and $det.reason) { [string]$det.reason } else { "recovered" }
        }
        $color = "Cyan"
    }
    else {
        $reason = $evName
        $detailTxt = if ($det) { ($det | ConvertTo-Json -Compress) } else { "" }
        $color = "Gray"
    }

    if ($detailTxt.Length -gt 78) {
        $detailTxt = $detailTxt.Substring(0, 75) + "..."
    }

    $text = ("[{0} IST] {1,-8} {2,-6} {3,-16} {4,-23} {5,5}  {6}" -f $ist, $pair, $mode, $evName, $reason, $scoreTxt, $detailTxt)
    return [PSCustomObject]@{
        Text  = $text
        Color = $color
    }
}

function Show-Banner {
    $runner = Get-RunnerBannerState
    $tally = Get-StartupTally -Path $JournalPath

    Write-Host "========================================================================================" -ForegroundColor Cyan
    Write-Host "  ADAM V7 LIVE MONITOR (READ-ONLY)  |  Closing this window will NOT stop ADAM_V7_Runner " -ForegroundColor Cyan
    Write-Host "========================================================================================" -ForegroundColor Cyan

    $aliveLabel = if ($runner.PidAlive) { "ALIVE (PID $($runner.Pid))" } elseif ($runner.Pid) { "NOT RUNNING (stale PID $($runner.Pid))" } else { "NOT RUNNING (no lock)" }
    $aliveColor = if ($runner.PidAlive -and -not $runner.KillSwitch) { "Green" } else { "Red" }
    $eqLabel = if ($null -ne $tally.Equity) { ('$' + ("{0:N2}" -f $tally.Equity)) } else { "--" }

    Write-Host ("  Runner Task : {0} | Lock: {1} | KILL_SWITCH: {2}" -f $runner.TaskState, $aliveLabel, $runner.KillSwitch) -ForegroundColor $aliveColor
    Write-Host ("  MT5 Demo    : #{0} | Equity (Startup): {1} | UTC Day: {2} | Startup: {3} IST" -f $tally.Mt5Login, $eqLabel, $tally.UtcDay, (Format-IstTime -IsoUtc $tally.StartupUtc)) -ForegroundColor White

    $execSummary = ("BAR_EVAL={0} (NO_SETUP={1}, SCORE<70={2}, SPIKE={3}, PLAN={4}) | ORDER_EXEC={5} placed, {6} rejected" -f `
        $tally.BarEval, $tally.NoSetup, $tally.ScoreBelowThreshold, $tally.SpikeBar, $tally.OrderPlan, $tally.OrderExecPlaced, $tally.OrderExecRejected)
    Write-Host ("  Tally       : {0}" -f $execSummary) -ForegroundColor Gray

    $guardSummary = ("RISK_REJECT={0} | CANCELS={1} (T1_RUNAWAY={2}, VA_UNFROZEN={3}, TTL_EXPIRED={4}) | STALE={5} | ERR={6}" -f `
        $tally.RiskReject, $tally.LimitCancels, $tally.LimitCancelByReason["LIMIT_T1_RUNAWAY"], $tally.LimitCancelByReason["LIMIT_VA_UNFROZEN"], $tally.LimitCancelByReason["LIMIT_TTL_EXPIRED"], $tally.StaleFeed, $tally.ErrorCount)
    Write-Host ("  Guards/Ops  : {0}" -f $guardSummary) -ForegroundColor Yellow

    if ($tally.RejectReasons.Count -gt 0) {
        $parts = foreach ($k in ($tally.RejectReasons.Keys | Sort-Object)) {
            $pairStr = ($tally.RejectPairs[$k] | Sort-Object) -join ","
            "{0}={1} ({2})" -f $k, $tally.RejectReasons[$k], $pairStr
        }
        Write-Host ("  Rejections  : {0}" -f ($parts -join " ; ")) -ForegroundColor Yellow
    }
    else {
        Write-Host "  Rejections  : None (0 risk or execution rejections since startup)" -ForegroundColor DarkGray
    }

    if (Test-Path -LiteralPath $ConsoleLogPath) {
        $tailConsole = Get-Content -LiteralPath $ConsoleLogPath -Tail 6 -Encoding UTF8 -ErrorAction SilentlyContinue
        if ($tailConsole) {
            Write-Host "  Console Tail:" -ForegroundColor Cyan
            foreach ($cl in $tailConsole) {
                $safe = $cl -replace '(Bearer\s+)[A-Za-z0-9._\-+/=]+', '$1[REDACTED]' -replace '((?:OANDA_API_KEY|MT5_PASSWORD|ADAM_DASHBOARD_TOKEN|ADAM_DASHBOARD_SHARE_TOKEN)\s*[=:]\s*)[^\s,;''"]+', '$1[REDACTED]'
                Write-Host ("    {0}" -f $safe) -ForegroundColor DarkCyan
            }
        }
    }

    $modeLabel = if ($HideNoSetup) { "HideNoSetup=ON" } else { "All Events" }
    Write-Host ("----------------------------------------------------------------------------------------" ) -ForegroundColor DarkGray
    Write-Host ("  Live Stream ({0}, Tail={1}) - Ctrl+C or close window safely at any time" -f $modeLabel, $Tail) -ForegroundColor DarkGray
    Write-Host ("----------------------------------------------------------------------------------------" ) -ForegroundColor DarkGray
}

Show-Banner

if (-not (Test-Path -LiteralPath $JournalPath)) {
    Write-Host "[WARN] Waiting for $JournalPath to be created..." -ForegroundColor Yellow
    if ($Snapshot) { exit 0 }
    while (-not (Test-Path -LiteralPath $JournalPath)) {
        Start-Sleep -Seconds 2
    }
}

if ($Snapshot) {
    Get-Content -LiteralPath $JournalPath -Tail $Tail -Encoding UTF8 | ForEach-Object {
        $ev = ConvertFrom-JsonSafe -Line $_
        $fmt = Format-EventLine -Ev $ev -SkipNoSetup:$HideNoSetup
        if ($null -ne $fmt) {
            Write-Host $fmt.Text -ForegroundColor $fmt.Color
        }
    }
    exit 0
}

Get-Content -LiteralPath $JournalPath -Tail $Tail -Wait -Encoding UTF8 | ForEach-Object {
    $ev = ConvertFrom-JsonSafe -Line $_
    $fmt = Format-EventLine -Ev $ev -SkipNoSetup:$HideNoSetup
    if ($null -ne $fmt) {
        Write-Host $fmt.Text -ForegroundColor $fmt.Color
    }
}
