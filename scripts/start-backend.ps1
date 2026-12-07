# ============================================================================
#  小忆 RAG 后端启动器：FastAPI + SQLite，单端口 8080
# ============================================================================

[CmdletBinding()]
param(
    [int]$Port = 8080,
    [int]$ReadyTimeoutSec = 120,
    [switch]$Quiet
)

$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $ScriptDir
$Backend = Join-Path $Root 'backend'
$LogDir = Join-Path $Root 'test-artifacts'
$PidFile = Join-Path $LogDir 'backend.pid'
$OutLog = Join-Path $LogDir 'backend.out.log'
$ErrLog = Join-Path $LogDir 'backend.err.log'

function Say($message, $color = 'Gray') {
    if (-not $Quiet) { Write-Host $message -ForegroundColor $color }
}

function Test-Port([int]$port) {
    [bool](Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
}

function Find-Python {
    $candidates = @(
        $env:PYTHON,
        (Join-Path $Root '.venv\Scripts\python.exe'),
        (Join-Path $Root 'backend\.venv\Scripts\python.exe')
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) { return $candidate }
    }
    $found = Get-Command python -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    throw '找不到 Python。请安装 Python 3.12+，或设置 PYTHON 指向 python.exe。'
}

$Python = Find-Python
Say "  Python: $Python" DarkGray
& $Python -c "import fastapi, uvicorn" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host '[错误] 缺少后端依赖，请先执行：' -ForegroundColor Red
    Write-Host "       $Python -m pip install -r backend\requirements.txt" -ForegroundColor Yellow
    return 1
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

if (Test-Port $Port) {
    Say "[提示] $Port 已被占用，停止旧实例..." Yellow
    foreach ($procId in (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue).OwningProcess) {
        if ($procId) { Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue }
    }
    Start-Sleep -Seconds 1
}

if (-not $env:STORAGE_ROOT) {
    $env:STORAGE_ROOT = Join-Path $Backend 'storage'
}
if (-not $env:JWT_SECRET) {
    $env:JWT_SECRET = 'dev-only-change-me-xiaoyi-rag-jwt-secret'
}

# mock 还是 real：优先读 backend/.env（用户已经填了 key 就说明他想用真模型），
# 其次才是环境变量，最后回落到 mock。
#
# 为什么不能无条件默认 mock：用户把 .env 填好、双击了启动器的场景下，
# 启动器会把 AI_PROVIDER=mock 写进环境变量，而环境变量优先级高于 .env —— 
# 结果是「配置全填对了，界面却一直是假回答」，且日志里看不出任何异常。
if (-not $env:AI_PROVIDER) {
    $envFile = Join-Path $Backend '.env'
    $fromFile = $null
    if (Test-Path -LiteralPath $envFile) {
        $match = Select-String -LiteralPath $envFile -Pattern '^\s*AI_PROVIDER\s*=\s*(\S+)' | Select-Object -First 1
        if ($match) { $fromFile = $match.Matches[0].Groups[1].Value.Trim() }
    }
    if ($fromFile) {
        $env:AI_PROVIDER = $fromFile
    } else {
        $env:AI_PROVIDER = 'mock'
    }
}

# 切到真实模型时，默认指向硅基流动的 OpenAI 兼容接口：向量用 BAAI/bge-m3（1024 维），
# 生成用 DeepSeek-V4-Flash。不覆盖已有的环境变量，所以手工设过的值仍然优先。
#
# 为什么在这里给默认值：这两个模型是当前项目的实测配置，漏写 EMBEDDING_MODEL 会
# 静默用上 config.py 里的 mock-embedding 占位名，真实接口会回 400，而错误信息
# 只提「模型不存在」，满屏找不到是哪里配错了。
if ($env:AI_PROVIDER -eq 'real') {
    if (-not $env:EMBEDDING_ENDPOINT) { $env:EMBEDDING_ENDPOINT = 'https://api.siliconflow.cn/v1' }
    if (-not $env:EMBEDDING_MODEL) { $env:EMBEDDING_MODEL = 'BAAI/bge-m3' }
    if (-not $env:LLM_ENDPOINT) { $env:LLM_ENDPOINT = 'https://api.siliconflow.cn/v1' }
    if (-not $env:LLM_MODEL) { $env:LLM_MODEL = 'deepseek-ai/DeepSeek-V4-Flash' }
}

Say "[1/2] 启动 FastAPI（端口 $Port，provider=$env:AI_PROVIDER）..." Yellow
$arguments = @('-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', "$Port")
$process = Start-Process -FilePath $Python -ArgumentList $arguments `
    -WorkingDirectory $Backend -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog
$process.Id | Set-Content -LiteralPath $PidFile -Encoding ascii

$healthUrl = "http://127.0.0.1:$Port/api/v1/health"
$deadline = (Get-Date).AddSeconds($ReadyTimeoutSec)
$ready = $false
while ((Get-Date) -lt $deadline) {
    try {
        $response = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 3
        if ($response.code -eq 0 -and $response.data.status -eq 'UP') {
            $ready = $true
            break
        }
    } catch {
        Start-Sleep -Milliseconds 500
    }
}

if (-not $ready) {
    Write-Host "[错误] 后端未在 $ReadyTimeoutSec 秒内就绪。" -ForegroundColor Red
    Write-Host "       日志：$ErrLog" -ForegroundColor Yellow
    try { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue } catch { }
    return 1
}

Say "[2/2] 健康检查通过" Green
if (-not $Quiet) {
    Write-Host ''
    Write-Host ('=' * 60) -ForegroundColor DarkCyan
    Write-Host '  后端已启动（关闭本窗口不会停止服务）' -ForegroundColor Green
    Write-Host "    API    http://127.0.0.1:$Port/api/v1" -ForegroundColor White
    Write-Host "    文档   http://127.0.0.1:$Port/api/docs" -ForegroundColor White
    Write-Host "    数据   $env:STORAGE_ROOT\ai-state.sqlite3" -ForegroundColor White
    Write-Host ''
    Write-Host '  停止服务：deploy\stop-backend.bat' -ForegroundColor DarkGray
    Write-Host ('=' * 60) -ForegroundColor DarkCyan
}

return 0
