param(
    [Parameter(Mandatory=$true)][ValidateSet('Stop', 'Uninstall')][string]$Mode,
    [switch]$Preview,
    [switch]$Interactive
)
$ErrorActionPreference = 'Stop'
$installRoot = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')
$manifestName = 'release-files.json'
$appName = 'StarFriendAssistant.exe'
$maintenanceFiles = @('manage-install.ps1', '停止助手.cmd', '卸载助手.cmd')

function Get-InstallPath([string]$RelativePath) {
    $parts = $RelativePath -split '[/\\]'
    if ($parts[0] -ieq 'data' -or $parts.Where({ $_ -in @('', '.', '..') -or $_ -match '[:*?"<>|\x00-\x1f]|[. ]$' })) {
        throw "安装清单包含无效路径 $RelativePath"
    }
    $path = $installRoot
    foreach ($part in $parts) {
        $path = Join-Path $path $part
        try {
            $item = Get-Item -LiteralPath $path -Force
        } catch [System.Management.Automation.ItemNotFoundException] {
            continue
        }
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            return $null
        }
    }
    return $path
}

function Get-InstallTasks([string]$AppPath) {
    $options = @('--scheduled-run', '--harvest-reminder', '--harvest-reminder-test', '--lock-pause-push-test')
    foreach ($task in Get-ScheduledTask) {
        if ($task.TaskPath -ne '\' -or $task.TaskName -cnotmatch '^StarGarden_[0-9a-f]{24}$') { continue }
        $actions = @($task.Actions)
        if ($actions.Count -eq 1 -and $actions[0].Execute -ieq $AppPath -and
            $actions[0].WorkingDirectory -ieq $installRoot -and $actions[0].Arguments -cin $options) {
            $task
        }
    }
}

function Stop-InstallProcesses($ReleaseHashes) {
    foreach ($relative in @($appName, 'tools/tesseract/tesseract.exe', 'tools/hdc/hdc.exe')) {
        if (-not $ReleaseHashes.ContainsKey($relative)) { continue }
        $expected = Get-InstallPath $relative
        if (-not $expected -or -not (Test-Path -LiteralPath $expected -PathType Leaf)) { continue }
        if ((Get-FileHash -LiteralPath $expected -Algorithm SHA256).Hash -ne $ReleaseHashes[$relative]) {
            Write-Warning "保留用户替换的程序 $relative"
            continue
        }
        $name = [IO.Path]::GetFileNameWithoutExtension($relative)
        foreach ($candidate in Get-Process -Name $name -ErrorAction SilentlyContinue) {
            # Open the process handle before checking its executable path so PID reuse cannot change the target.
            try {
                $null = $candidate.Handle
                $actual = $candidate.Path
            } catch {
                Write-Warning "无法核对进程 $name (PID $($candidate.Id)) 的路径，已跳过。"
                continue
            }
            if (-not $actual -or $actual -ine $expected) { continue }
            Write-Host "停止 $expected (PID $($candidate.Id))"
            if ($Preview) { continue }
            try {
                if ($relative -eq $appName -and $candidate.CloseMainWindow() -and $candidate.WaitForExit(5000)) {
                    continue
                }
                $candidate.Kill()
            } catch [InvalidOperationException] {
                if (-not $candidate.HasExited) { throw }
            }
            if (-not $candidate.WaitForExit(5000)) { throw "进程未停止 $($candidate.Id)" }
        }
    }
}

function Remove-ReleaseFiles($Records) {
    $directories = @{}
    $pending = $false
    foreach ($record in $Records) {
        $relative = [string]$record.path
        $path = Get-InstallPath $relative
        if (-not $path) {
            Write-Warning "保留链接或链接下的文件 $relative"
            continue
        }
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
        try {
            if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $record.sha256) {
                Write-Host "保留改动过的文件 $relative"
                continue
            }
            if ($Preview) {
                Write-Host "将移除 $relative"
            } else {
                Remove-Item -LiteralPath $path -Force
            }
        } catch {
            Write-Warning "未能移除 $relative，关闭占用它的程序后可重试。$($_.Exception.Message)"
            $pending = $true
            continue
        }
        $parent = Split-Path -LiteralPath $path
        while ($parent -and $parent -ine $installRoot) {
            $directories[$parent] = $true
            $parent = Split-Path -LiteralPath $parent
        }
    }
    if (-not $Preview) {
        foreach ($directory in ($directories.Keys | Sort-Object Length -Descending)) {
            $relative = $directory.Substring($installRoot.Length + 1)
            $safe = Get-InstallPath $relative
            if ($safe -and (Test-Path -LiteralPath $safe -PathType Container) -and
                -not (Get-ChildItem -LiteralPath $safe -Force | Select-Object -First 1)) {
                [IO.Directory]::Delete($safe, $false)
            }
        }
    }
    return $pending
}

$exitCode = 0
try {
    # Verify the install root and its ancestors before any process/task operations or file removal.
    $ancestor = $installRoot
    while ($ancestor) {
        $item = Get-Item -LiteralPath $ancestor -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "安装路径经过链接 $ancestor" }
        $ancestor = $item.Parent.FullName
    }
    $manifestPath = Get-InstallPath $manifestName
    if (-not $manifestPath -or -not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw '找不到发布包文件清单，请在解压后的 StarFriendAssistant 目录中运行脚本。'
    }
    $manifestHash = (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash
    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest.product -cne 'StarFriendAssistant' -or $manifest.schema -ne 1) { throw '发布包文件清单格式无效。' }
    $seen = @{}
    foreach ($record in $manifest.files) {
        $relative = ([string]$record.path).Replace('\', '/')
        if ($relative -ieq $manifestName -or $seen.ContainsKey($relative) -or $record.sha256 -notmatch '^[0-9a-f]{64}$') {
            throw "发布包文件清单条目无效 $relative"
        }
        $null = Get-InstallPath $relative
        $seen[$relative] = [string]$record.sha256
    }
    if (-not $seen.ContainsKey($appName)) { throw '发布包文件清单缺少程序记录。' }
    $appPath = Join-Path $installRoot $appName
    if ($Interactive -and -not $Preview) {
        Write-Host "当前安装目录 $installRoot"
        if ($Mode -eq 'Uninstall') { Write-Host '将取消该目录的 Windows 计划任务并卸载发布文件。data 和用户文件会保留。' }
        Write-Host '停止此目录随包提供的 HDC 可能中断共用该服务的连接。'
        if ((Read-Host '输入 Y 继续') -ine 'y') { return }
    }
    foreach ($task in Get-InstallTasks $appPath) {
        if ($task.State -eq 'Running') {
            Write-Host "停止计划任务 $($task.TaskName)"
            if (-not $Preview) { $task | Stop-ScheduledTask }
        }
        if ($Mode -eq 'Uninstall') {
            Write-Host "移除计划任务 $($task.TaskName)"
            if (-not $Preview) { $task | Unregister-ScheduledTask -Confirm:$false }
        }
    }
    Stop-InstallProcesses $seen
    if ($Mode -eq 'Uninstall') {
        $pending = Remove-ReleaseFiles @($manifest.files | Where-Object { $_.path -notin $maintenanceFiles })
        if ($pending) { throw '部分发布文件暂时无法移除，卸载入口已保留。' }
        if (Remove-ReleaseFiles @($manifest.files | Where-Object { $_.path -in $maintenanceFiles })) {
            throw '未能移除全部卸载入口。'
        }
        if (-not $Preview -and (Get-InstallPath $manifestName) -and
            (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash -eq $manifestHash) {
            Remove-Item -LiteralPath $manifestPath -Force
        }
        Write-Host '卸载处理完成。data 和保留的文件仍在当前目录。'
    } else {
        Write-Host '运行中的本安装进程已处理。未来的 Windows 计划任务仍按原设置运行。'
    }
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    $exitCode = 1
} finally {
    if ($Interactive) { $null = Read-Host '按 Enter 关闭' }
}
exit $exitCode
