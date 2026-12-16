[CmdletBinding()]
param([switch]$NoBrowser)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $root

$logDir = Join-Path $root "var\logs"
$runDir = Join-Path $root "var\run"
New-Item -ItemType Directory -Force -Path $logDir, $runDir | Out-Null

$apiUrl = "http://127.0.0.1:8000"
$apiLog = Join-Path $logDir "api.log"
$apiErrLog = Join-Path $logDir "api.err.log"
$workerLog = Join-Path $logDir "worker.log"
$workerErrLog = Join-Path $logDir "worker.err.log"
$migrationLog = Join-Path $logDir "migrate.log"
$migrationErrLog = Join-Path $logDir "migrate.err.log"
$apiPidFile = Join-Path $runDir "api.pid"
$workerPidFile = Join-Path $runDir "worker.pid"

function Write-Step([string]$Message) {
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Read-LogTail([string]$Path) {
    if (-not (Test-Path $Path)) {
        return "（日志文件尚未生成：$Path）"
    }
    return ((Get-Content -Path $Path -Tail 20 -ErrorAction SilentlyContinue) -join [Environment]::NewLine)
}

function Test-ResearchFlowApi {
    try {
        $openapi = Invoke-RestMethod -Uri "$apiUrl/openapi.json" -TimeoutSec 2
        if ($openapi.info.title -ne "ResearchFlow AI") {
            return $false
        }
        $health = Invoke-RestMethod -Uri "$apiUrl/health" -TimeoutSec 2
        return $health.status -eq "ok"
    }
    catch {
        return $false
    }
}

function Test-WorkerRunning {
    try {
        $processes = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction Stop
        foreach ($process in $processes) {
            if ($process.CommandLine -match "-m\s+researchflow\.worker") {
                return $true
            }
        }
    }
    catch {
        return $false
    }
    return $false
}

try {
    $uvCommand = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uvCommand) {
        throw "未找到 uv。请先安装 uv：https://docs.astral.sh/uv/"
    }
    $uv = $uvCommand.Source

    if (-not (Test-Path (Join-Path $root ".env"))) {
        throw "未找到 .env。请先复制 .env.example 为 .env，并填写 DATABASE_URL 与 DEEPSEEK_API_KEY。"
    }

    Set-Location $root

    if (-not (Test-Path (Join-Path $root ".venv\Scripts\python.exe"))) {
        Write-Step "首次运行：正在安装依赖（uv sync --extra dev）"
        & $uv sync --extra dev
        if ($LASTEXITCODE -ne 0) {
            throw "依赖安装失败。请在项目目录运行 uv sync --extra dev 查看详细错误。"
        }
    }

    Write-Step "检查数据库迁移"
    $migration = Start-Process -FilePath $uv `
        -ArgumentList @("run", "alembic", "upgrade", "head") `
        -WorkingDirectory $root -WindowStyle Hidden -Wait -PassThru `
        -RedirectStandardOutput $migrationLog -RedirectStandardError $migrationErrLog
    if ($migration.ExitCode -ne 0) {
        $detail = Read-LogTail $migrationErrLog
        throw "数据库迁移失败。请确认 PostgreSQL 已启动且 .env 中 DATABASE_URL 正确。日志：$migrationLog`n$detail"
    }

    $apiAction = "已在运行"
    if (-not (Test-ResearchFlowApi)) {
        $listener = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($listener) {
            throw "端口 8000 已被其他程序占用（PID $($listener.OwningProcess)），无法启动 ResearchFlow API。"
        }

        Write-Step "启动 API（后台运行，日志：$apiLog）"
        $apiProcess = Start-Process -FilePath $uv `
            -ArgumentList @("run", "uvicorn", "researchflow.main:app", "--host", "127.0.0.1", "--port", "8000") `
            -WorkingDirectory $root -WindowStyle Hidden `
            -RedirectStandardOutput $apiLog -RedirectStandardError $apiErrLog -PassThru
        Set-Content -Path $apiPidFile -Value $apiProcess.Id -Encoding ASCII

        $healthy = $false
        for ($attempt = 1; $attempt -le 60; $attempt++) {
            Start-Sleep -Milliseconds 500
            if (Test-ResearchFlowApi) {
                $healthy = $true
                break
            }
            if ($apiProcess.HasExited) {
                break
            }
        }
        if (-not $healthy) {
            $detail = Read-LogTail $apiErrLog
            throw "API 启动失败。错误日志：$apiErrLog`n$detail"
        }
        $apiAction = "已启动"
    }

    $workerAction = "已在运行"
    if (-not (Test-WorkerRunning)) {
        Write-Step "启动 Worker（后台运行，日志：$workerLog）"
        $workerProcess = Start-Process -FilePath $uv `
            -ArgumentList @("run", "python", "-u", "-m", "researchflow.worker") `
            -WorkingDirectory $root -WindowStyle Hidden `
            -RedirectStandardOutput $workerLog -RedirectStandardError $workerErrLog -PassThru
        Set-Content -Path $workerPidFile -Value $workerProcess.Id -Encoding ASCII

        $workerReady = $false
        for ($attempt = 1; $attempt -le 20; $attempt++) {
            Start-Sleep -Milliseconds 500
            if (Test-WorkerRunning) {
                $workerReady = $true
                break
            }
            if ($workerProcess.HasExited) {
                break
            }
        }
        if (-not $workerReady) {
            $detail = Read-LogTail $workerErrLog
            throw "Worker 启动失败。错误日志：$workerErrLog`n$detail"
        }
        $workerAction = "已启动"
    }

    Write-Host ""
    Write-Host "ResearchFlow AI 已就绪" -ForegroundColor Green
    Write-Host "  API    : $apiAction（$apiUrl）"
    Write-Host "  Worker : $workerAction"
    Write-Host "  日志   : $logDir"
    Write-Host "  停止   : 双击 stop_researchflow.bat"
    Write-Host ""

    if (-not $NoBrowser) {
        Start-Process $apiUrl
        Start-Sleep -Seconds 3
    }
}
catch {
    Write-Host ""
    Write-Host "启动失败：$($_.Exception.Message)" -ForegroundColor Red
    Write-Host "日志目录：$logDir" -ForegroundColor Yellow
    exit 1
}
