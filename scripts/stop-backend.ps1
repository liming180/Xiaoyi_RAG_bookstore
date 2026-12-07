# ============================================================================
#  停止小忆 RAG 后端（FastAPI 8080）
# ============================================================================

param([switch]$Quiet)

$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$PidFile = Join-Path $Root 'test-artifacts\backend.pid'
$killed = 0

if (-not $Quiet) {
    Write-Host ''
    Write-Host '正在停止后端服务...' -ForegroundColor Yellow
}

if (Test-Path -LiteralPath $PidFile) {
    $savedPid = (Get-Content -LiteralPath $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($savedPid -and $savedPid -match '^\d+$') {
        $process = Get-Process -Id ([int]$savedPid) -ErrorAction SilentlyContinue
        if ($process) {
            if (-not $Quiet) { Write-Host "  停止 PID $savedPid" }
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
            $killed++
        }
    }
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
}

foreach ($procId in (Get-NetTCPConnection -State Listen -LocalPort 8080 -ErrorAction SilentlyContinue).OwningProcess) {
    if ($procId) {
        if (-not $Quiet) { Write-Host "  停止端口 8080 的 PID $procId" }
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
        $killed++
    }
}

Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -match 'uvicorn.*app\.main:app' } |
    ForEach-Object {
        if (-not $Quiet) { Write-Host "  补杀 PID $($_.ProcessId)" }
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        $killed++
    }

Start-Sleep -Seconds 1
if (-not $Quiet) {
    if ($killed -eq 0) {
        Write-Host '没有发现正在运行的后端进程。' -ForegroundColor Green
    } else {
        Write-Host "已停止 $killed 个进程。" -ForegroundColor Green
    }
    Write-Host ''
}
