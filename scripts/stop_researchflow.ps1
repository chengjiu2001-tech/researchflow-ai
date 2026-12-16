[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$runDir = Join-Path $root "var\run"
$apiPidFile = Join-Path $runDir "api.pid"
$workerPidFile = Join-Path $runDir "worker.pid"

function Write-Step([string]$Message) {
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Stop-ProcessTree([int]$ProcessId) {
    & taskkill.exe /PID $ProcessId /T /F *> $null
}

function Test-ProcessMatches([int]$ProcessId, [string]$Pattern) {
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
    if (-not $process -or -not $process.CommandLine) {
        return $false
    }
    return $process.CommandLine -match $Pattern
}

function Get-ResearchFlowProcesses([string]$Pattern) {
    $found = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -match "^(python|uv|uvicorn)\.exe$" -and $_.CommandLine -match $Pattern
    }
    return @($found)
}

function Stop-ResearchFlowGroup([string]$Pattern) {
    $found = Get-ResearchFlowProcesses $Pattern
    if ($found.Count -eq 0) {
        return $false
    }
    $parents = @($found | ForEach-Object { $_.ParentProcessId })
    $roots = @($found | Where-Object { $parents -notcontains $_.ProcessId })
    foreach ($process in $roots) {
        Stop-ProcessTree $process.ProcessId
    }
    return $true
}

$apiStopped = $false
$workerStopped = $false

if (Test-Path $apiPidFile) {
    $apiPid = Get-Content -Path $apiPidFile -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($apiPid -and $apiPid -match "^\d+$" -and (Test-ProcessMatches ([int]$apiPid) "researchflow\.main:app")) {
        Write-Step "停止 API（PID $apiPid）"
        Stop-ProcessTree ([int]$apiPid)
        $apiStopped = $true
    }
    Remove-Item -Path $apiPidFile -Force -ErrorAction SilentlyContinue
}

if (Stop-ResearchFlowGroup "researchflow\.main:app") {
    if (-not $apiStopped) {
        Write-Step "停止 API"
    }
    $apiStopped = $true
}

if (Test-Path $workerPidFile) {
    $workerPid = Get-Content -Path $workerPidFile -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($workerPid -and $workerPid -match "^\d+$" -and (Test-ProcessMatches ([int]$workerPid) "-m\s+researchflow\.worker")) {
        Write-Step "停止 Worker（PID $workerPid）"
        Stop-ProcessTree ([int]$workerPid)
        $workerStopped = $true
    }
    Remove-Item -Path $workerPidFile -Force -ErrorAction SilentlyContinue
}

if (Stop-ResearchFlowGroup "-m\s+researchflow\.worker") {
    if (-not $workerStopped) {
        Write-Step "停止 Worker"
    }
    $workerStopped = $true
}

$stoppedSomething = $apiStopped -or $workerStopped

if ($stoppedSomething) {
    Write-Host ""
    Write-Host "ResearchFlow AI 已停止。" -ForegroundColor Green
    Start-Sleep -Seconds 2
}
else {
    Write-Host "没有找到正在运行的 ResearchFlow API 或 Worker。" -ForegroundColor Yellow
    Start-Sleep -Seconds 2
}
