#requires -Version 5.1
param(
    [string]$PythonExe,
    [switch]$MarketFactors,
    [switch]$MonthlyAcceptance,
    [guid]$BindingId = [guid]::Empty
)
$ErrorActionPreference = 'Stop'
if ($MarketFactors -and $MonthlyAcceptance) { throw 'Select a single worker.' }
$project = Split-Path -Parent $PSScriptRoot
$runs = Join-Path $project '.tmp\early-history-runs'
if ($MarketFactors) { $runs = Join-Path $project '.tmp\market-factor-runs' }
if ($MonthlyAcceptance) { $runs = Join-Path $project '.tmp\monthly-acceptance-runs' }
Set-Location -LiteralPath $project

# Task Scheduler keeps the registered invocation stable. Every actual start gets
# fresh logs, including a start after a non-zero exit or interrupted Windows login.
$shell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
function WorkerArguments([guid]$id) {
    if ($MonthlyAcceptance) {
        return '-NoProfile -NonInteractive -WindowStyle Hidden -File "{0}" -MonthlyAcceptance -BindingId {1}' -f $PSCommandPath, $id
    }
    if ($MarketFactors) {
        return '-NoProfile -NonInteractive -WindowStyle Hidden -File "{0}" -MarketFactors -BindingId {1}' -f $PSCommandPath, $id
    }
    '-NoProfile -NonInteractive -WindowStyle Hidden -File "{0}" -BindingId {1}' -f $PSCommandPath, $id
}
if ($BindingId -ne [guid]::Empty) {
    $binding = Join-Path $runs $BindingId.ToString()
    $request = Get-Content -LiteralPath (Join-Path $binding 'request.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $run = (New-Item -Path (Join-Path $binding ([guid]::NewGuid().ToString())) -ItemType Directory).FullName
    $env:QUANT_CONFIG = $request.config
    $env:QUANT_DATA_ROOT = $request.data_root
    $exitCode = 1
    try {
        $arguments = '-X utf8 -u -B scripts/early_history.py run --stage all --write'
        if ($MarketFactors) { $arguments = '-X utf8 -u -B scripts/market_factor_history.py task-follow --write' }
        if ($MonthlyAcceptance) { $arguments = '-X utf8 -u -B scripts/history_monthly_acceptance.py follow --write' }
        $process = Start-Process -FilePath $request.python -ArgumentList $arguments `
            -WorkingDirectory $project -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput (Join-Path $run 'stdout.log') -RedirectStandardError (Join-Path $run 'stderr.log')
        # Windows PowerShell 5.1 must retain the native handle to read ExitCode after exit.
        $null = $process.Handle
        @{ pid = $process.Id; started = $process.StartTime.ToUniversalTime().ToString('o') } |
            ConvertTo-Json | Set-Content -LiteralPath (Join-Path $run 'started.json') -Encoding UTF8
        $process.WaitForExit()
        if ($null -eq $process.ExitCode) { throw 'Windows did not return the worker exit code.' }
        $exitCode = [int]$process.ExitCode
    } finally {
        @{ exit_code = $exitCode; finished = [DateTimeOffset]::Now.ToString('o') } |
            ConvertTo-Json | Set-Content -LiteralPath (Join-Path $run 'result.json') -Encoding UTF8
    }
    if ($exitCode -eq 0 -and $request.task) {
        $task = Get-ScheduledTask -TaskPath '\' -TaskName $request.task -ErrorAction Stop
        if ($task.Actions.Count -eq 1 -and $task.Actions[0].Execute -eq $shell -and $task.Actions[0].Arguments -eq (WorkerArguments $BindingId)) {
            Unregister-ScheduledTask -TaskPath '\' -TaskName $request.task -Confirm:$false
        }
    }
    exit $exitCode
}

if (-not $PythonExe) { $PythonExe = Join-Path $project '.tmp\research-lab-venv\Scripts\python.exe' }
$python = (Get-Command $PythonExe -CommandType Application -ErrorAction Stop).Source
$info = & $python -X utf8 -B -c "import json,sys;sys.path.insert(0,'src');from quant_core.config import load_settings;s=load_settings();print(json.dumps(dict(config=str(s.config_path),data_root=str(s.data_root),warehouse=str(s.warehouse))))"
if ($LASTEXITCODE -ne 0) { throw 'Could not resolve the history data configuration.' }
$paths = $info | ConvertFrom-Json
$hash = [Security.Cryptography.SHA256]::Create()
try {
    $key = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($paths.warehouse.ToUpperInvariant()))).Replace('-', '').Substring(0, 16)
} finally { $hash.Dispose() }
$taskName = "Quant-EarlyHistory-$key"
if ($MarketFactors) { $taskName = "Quant-MarketFactors-$key" }
if ($MonthlyAcceptance) { $taskName = "Quant-MonthlyAcceptance-$key" }
$existing = Get-ScheduledTask -TaskPath '\' -TaskName $taskName -ErrorAction SilentlyContinue
$userSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
if ($existing) {
    $action = $existing.Actions[0]
    $id = [guid]::Empty
    $principalId = $existing.Principal.UserId
    if ($principalId -notlike 'S-1-*') {
        $principalId = ([Security.Principal.NTAccount]$principalId).Translate([Security.Principal.SecurityIdentifier]).Value
    }
    if ($existing.Actions.Count -ne 1 -or $action.Execute -ne $shell -or $action.WorkingDirectory -ne $project -or
        $existing.Triggers.Count -ne 0 -or $principalId -ne $userSid -or $existing.Principal.LogonType -ne 'Interactive' -or $existing.Principal.RunLevel -ne 'Limited' -or
        $existing.Settings.MultipleInstances -ne 'IgnoreNew' -or
        -not [guid]::TryParse(($action.Arguments -split ' ')[-1], [ref]$id) -or $action.Arguments -ne (WorkerArguments $id)) {
        throw "Unexpected definition for $taskName."
    }
    $binding = Join-Path $runs $id.ToString()
    $request = Get-Content -LiteralPath (Join-Path $binding 'request.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($request.task -ne $taskName -or $request.user_sid -ne $userSid -or $request.python -ne $python -or
        $request.config -ne $paths.config -or $request.data_root -ne $paths.data_root) {
        throw "Existing task $taskName is bound to another owner or configuration."
    }
    if (($MarketFactors -or $MonthlyAcceptance) -and $existing.State -eq 'Running') {
        [pscustomobject]@{ task = $taskName; runs = $binding; state = 'Running' }
        return
    }
    if ($existing.State -ne 'Ready') { throw "Task $taskName is $($existing.State)." }
    foreach ($prior in Get-ChildItem -LiteralPath $binding -Directory) {
        $started = Join-Path $prior.FullName 'started.json'
        if ((Test-Path -LiteralPath $started) -and -not (Test-Path -LiteralPath (Join-Path $prior.FullName 'result.json'))) {
            $record = Get-Content -LiteralPath $started -Raw -Encoding UTF8 | ConvertFrom-Json
            $process = Get-Process -Id $record.pid -ErrorAction SilentlyContinue
            if ($process -and $process.StartTime.ToUniversalTime() -eq ([datetimeoffset]$record.started).UtcDateTime) {
                throw "Previous history worker $($record.pid) is still running."
            }
        }
    }
} else {
    $id = [guid]::NewGuid()
    $binding = (New-Item -Path (Join-Path $runs $id.ToString()) -ItemType Directory -Force).FullName
    @{ python = $python; config = $paths.config; data_root = $paths.data_root; task = $taskName; user_sid = $userSid } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $binding 'request.json') -Encoding UTF8
    $action = New-ScheduledTaskAction -Execute $shell -Argument (WorkerArguments $id) -WorkingDirectory $project
    $principal = New-ScheduledTaskPrincipal -UserId $userSid -LogonType Interactive -RunLevel Limited
    $options = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskPath '\' -TaskName $taskName -Action $action -Principal $principal -Settings $options -ErrorAction Stop | Out-Null
}
Start-ScheduledTask -TaskPath '\' -TaskName $taskName -ErrorAction Stop
[pscustomobject]@{ task = $taskName; runs = $binding }
