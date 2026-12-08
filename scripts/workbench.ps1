#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('Start', 'Stop', 'InstallShortcuts')]
    [string]$Action = 'Start',
    [switch]$Dialog
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$app = Join-Path $project 'ui\app.py'
$venv = Join-Path $project '.tmp\workbench-venv'
$python = Join-Path $venv 'Scripts\python.exe'
$scratch = Join-Path $project '.tmp'
$state = Join-Path $scratch 'workbench-launcher'
$lease = Join-Path $state 'launch-id.txt'
$url = 'http://127.0.0.1:8501'
$quotedApp = [regex]::Escape($app)
$appCommand = '(?i)^(?:"[^"]+"|[^"\s]+)\s+(?:(?:-[IBEsu]+\s+)*-m\s+streamlit\s+|"[^"]+\\streamlit\.exe"\s+)run\s+(?:"' +
    $quotedApp + '"|' + $quotedApp + ')(?=\s|$)'

function Show-Message([string]$Message, [switch]$Failure) {
    if ($Dialog) {
        $shell = New-Object -ComObject WScript.Shell
        $icon = if ($Failure) { 16 } else { 64 }
        [void]$shell.Popup($Message, 30, 'Quant Research Workbench', ($icon -bor 0x10000 -bor 0x40000))
    } elseif ($Failure) {
        [Console]::Error.WriteLine($Message)
    } else {
        Write-Output $Message
    }
}

function Assert-LocalState {
    foreach ($path in @($scratch, $state, $lease)) {
        $item = Get-Item -LiteralPath $path -ErrorAction SilentlyContinue
        if ($item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw '启动器状态路径包含链接，请检查 .tmp/workbench-launcher。'
        }
    }
}

function Test-LocalListener {
    $listeners = @([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners() |
        Where-Object Port -eq 8501)
    if ($listeners.Count -eq 0) { return $false }
    if ($listeners.Count -ne 1 -or -not $listeners[0].Address.Equals([Net.IPAddress]::Loopback)) {
        throw '端口 8501 已被占用，或监听地址无法确认。请检查占用程序。'
    }
    return $true
}

function Get-Listener {
    if (-not (Test-LocalListener)) { return }

    $connections = @(Get-NetTCPConnection -LocalPort 8501 -State Listen -ErrorAction SilentlyContinue)
    # A wildcard, non-loopback, or unverifiable listener is never opened.
    if ($connections.Count -ne 1 -or $connections[0].LocalAddress -ne '127.0.0.1') {
        throw '端口 8501 已被占用，或监听地址无法确认。请检查占用程序。'
    }
    $ownerId = $connections[0].OwningProcess
    $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$ownerId"
    if (-not $owner -or $owner.Name -notin @('python.exe', 'pythonw.exe') -or
        $owner.CommandLine -notmatch $appCommand) {
        throw "端口 8501 已被其他或无法识别的程序占用（PID $ownerId）。请检查占用程序。"
    }
    return $owner
}

function Test-Http([string]$Path, [string]$ExpectedBody) {
    $request = [Net.HttpWebRequest]::Create("$url$Path")
    $request.Proxy = $null
    $request.AllowAutoRedirect = $false
    $request.Timeout = 800
    $request.ReadWriteTimeout = 800
    $response = $null
    try {
        $response = $request.GetResponse()
        if ([int]$response.StatusCode -ne 200) { return $false }
        if (-not $ExpectedBody) { return $true }
        $reader = New-Object IO.StreamReader($response.GetResponseStream())
        try { return $reader.ReadToEnd().Trim() -ceq $ExpectedBody }
        finally { $reader.Dispose() }
    } catch [Net.WebException] {
        return $false
    } finally {
        if ($response) { $response.Dispose() }
    }
}

function Test-LaunchId($Process, [string]$LaunchId) {
    return $Process.CommandLine -match $appCommand -and
        $Process.CommandLine -match "\s--\s+quant-workbench-launch-$LaunchId\s*$"
}

function Get-OwnedProcesses([string]$LaunchId) {
    if ($LaunchId -cnotmatch '^[a-f0-9]{32}$') {
        throw '启动器状态标识无效，无法安全识别进程。'
    }
    Get-CimInstance Win32_Process -Filter "Name='python.exe' AND CommandLine LIKE '%quant-workbench-launch-$LaunchId%'" |
        Where-Object { Test-LaunchId $_ $LaunchId }
}

function Stop-OwnedProcesses([string]$LaunchId) {
    # Windows venv can use a redirector plus a Python child. Both carry the unique launch ID.
    $owned = @(Get-OwnedProcesses $LaunchId | Sort-Object CreationDate -Descending)
    foreach ($record in $owned) {
        $process = Get-Process -Id $record.ProcessId -ErrorAction SilentlyContinue
        if (-not $process) { continue }
        try {
            # Open a handle before checking the creation time to protect against PID reuse.
            [void]$process.Handle
            $started = $process.StartTime.ToUniversalTime()
            $recorded = $record.CreationDate.ToUniversalTime()
            if ([Math]::Abs(($started - $recorded).TotalMilliseconds) -lt 1) {
                $process.Kill()
                [void]$process.WaitForExit(5000)
            }
        } catch [InvalidOperationException] {
            if (Get-Process -Id $record.ProcessId -ErrorAction SilentlyContinue) { throw }
        } finally {
            $process.Dispose()
        }
    }
    if (@(Get-OwnedProcesses $LaunchId).Count) {
        throw '已标记的工作台进程仍在运行，请稍后重试关闭。'
    }
    Remove-Item -LiteralPath $lease
    return ($owned.Count -gt 0)
}

function Open-ReadyWorkbench($Child, [string]$LaunchId, [string]$LogPath, [switch]$ExistingListener) {
    $deadline = [DateTime]::UtcNow.AddSeconds(35)
    do {
        if ($Child -and $Child.HasExited) {
            throw "工作台启动进程已退出。请检查 $LogPath"
        }
        $ready = (Test-Http '/_stcore/health' 'ok') -and (Test-Http '/' '')
        # Reject an unresponsive foreign listener promptly. Always check the current owner before opening.
        if ($ready -or $ExistingListener) {
            $owner = Get-Listener
            $ExistingListener = $false
            if ($owner -and $LaunchId -and -not (Test-LaunchId $owner $LaunchId)) {
                throw '启动期间 8501 被另一个进程占用。'
            }
            if ($owner -and $ready) {
                Start-Process $url
                return
            }
        }
        Start-Sleep -Milliseconds 120
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "工作台在 35 秒内未就绪。请检查端口及启动日志 $LogPath"
}

function Start-Workbench {
    if (Test-LocalListener) {
        Open-ReadyWorkbench $null '' '' -ExistingListener
        return
    }
    Assert-LocalState
    if (-not (Test-Path -LiteralPath $python -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $venv 'pyvenv.cfg') -PathType Leaf)) {
        throw '找不到前端虚拟环境 .tmp/workbench-venv。请按 README 创建并安装前端依赖。'
    }
    if (-not (Test-Path -LiteralPath $app -PathType Leaf)) { throw '找不到 Quant 的 ui/app.py。' }
    [void][IO.Directory]::CreateDirectory($state)
    if (Test-Path -LiteralPath $lease -PathType Leaf) {
        $previous = [IO.File]::ReadAllText($lease).Trim()
        if (@(Get-OwnedProcesses $previous).Count) {
            Open-ReadyWorkbench $null $previous (Join-Path $state "$previous.stderr.log")
            return
        }
        Remove-Item -LiteralPath $lease
    }

    $launchId = [guid]::NewGuid().ToString('N')
    $probeLog = Join-Path $state "$launchId.dependencies.log"
    $probeArgs = '-I -c "import importlib.util, sys; missing=[m for m in (''streamlit'',''plotly'',''duckdb'',''pandas'') if importlib.util.find_spec(m) is None]; sys.stderr.write(''missing: '' + '',''.join(missing) + ''\n'') if missing else None; sys.exit(1 if missing else 0)"'
    $probe = Start-Process -FilePath $python -ArgumentList $probeArgs `
        -WorkingDirectory $project -WindowStyle Hidden -RedirectStandardError $probeLog -PassThru -Wait
    if ($probe.ExitCode -ne 0) {
        throw "前端依赖缺失或无法导入。请按 README 检查现有虚拟环境。详细信息见 $probeLog"
    }
    if (Test-LocalListener) {
        Open-ReadyWorkbench $null '' '' -ExistingListener
        return
    }

    $stdout = Join-Path $state "$launchId.stdout.log"
    $stderr = Join-Path $state "$launchId.stderr.log"
    [IO.File]::WriteAllText($lease, $launchId)
    try {
        $command = '-I -m streamlit run "{0}" --server.address 127.0.0.1 --server.port 8501 --server.headless true --browser.gatherUsageStats false -- quant-workbench-launch-{1}' -f $app, $launchId
        $child = Start-Process -FilePath $python -ArgumentList $command -WorkingDirectory $project `
            -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
        Open-ReadyWorkbench $child $launchId $stderr
    } catch {
        [void](Stop-OwnedProcesses $launchId)
        throw
    }
}

function Install-Shortcuts {
    $desktop = [Environment]::GetFolderPath('DesktopDirectory')
    if (-not $desktop -or -not (Test-Path -LiteralPath $desktop -PathType Container)) {
        throw '找不到当前 Windows 用户的桌面目录。'
    }
    $shell = New-Object -ComObject WScript.Shell
    $target = Join-Path $PSHOME 'powershell.exe'
    # A caller may use PowerShell 7. The shortcut always uses Windows PowerShell.
    if (-not (Test-Path -LiteralPath $target)) {
        $target = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    }
    $links = foreach ($spec in @(
        @{ Name = 'Quant Research Workbench'; Mode = 'Start'; Icon = 14 },
        @{ Name = 'Quant Research Workbench - Stop'; Mode = 'Stop'; Icon = 131 }
    )) {
        $path = Join-Path $desktop ($spec.Name + '.lnk')
        $link = $shell.CreateShortcut($path)
        $arguments = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" -Action {1} -Dialog' -f $PSCommandPath, $spec.Mode
        if ((Test-Path -LiteralPath $path) -and ($link.TargetPath -ne $target -or $link.Arguments -ne $arguments)) {
            throw "桌面已有不同的同名快捷方式 $($spec.Name)，请先重命名该快捷方式。"
        }
        $link.TargetPath = $target
        $link.Arguments = $arguments
        $link.WorkingDirectory = $project
        $link.Description = "$($spec.Mode) Quant Research Workbench"
        $link.IconLocation = (Join-Path $env:SystemRoot 'System32\imageres.dll') + ",$($spec.Icon)"
        $link
    }
    foreach ($link in $links) { $link.Save() }
}

$mutex = [Threading.Mutex]::new($false, 'Local\QuantResearchWorkbench8501')
$locked = $false
$message = $null
$failure = $null
try {
    try { $locked = $mutex.WaitOne(75000) }
    catch [Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw '另一个工作台启动器仍在运行，请稍后重试。' }
    switch ($Action) {
        'InstallShortcuts' {
            Install-Shortcuts
            $message = '已创建桌面的 Quant Research Workbench 启动和关闭快捷方式。'
        }
        'Start' { Start-Workbench }
        'Stop' {
            Assert-LocalState
            if ((Test-Path -LiteralPath $lease -PathType Leaf) -and
                (Stop-OwnedProcesses ([IO.File]::ReadAllText($lease).Trim()))) {
                $message = '已关闭由本启动器创建的工作台。'
            } else {
                $message = '没有由本启动器创建的工作台可关闭。'
            }
        }
    }
} catch {
    $failure = $_.Exception.Message
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
if ($failure) {
    Show-Message $failure -Failure
    exit 1
}
if ($message) { Show-Message $message }
