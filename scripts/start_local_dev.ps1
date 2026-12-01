param(
    [ValidateRange(1024, 65535)][int]$Port = 18757,
    [string]$EnvFile,
    [switch]$Migrate,
    [switch]$WorkerOnly
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)

if (-not $EnvFile) {
    $pointer = '.local/knowledge-current.txt'
    if (Test-Path -LiteralPath $pointer) {
        $runPath = (Get-Content -LiteralPath $pointer -Encoding UTF8 -Raw).Trim()
        $EnvFile = Join-Path $runPath 'env.ps1'
    }
}
if ($EnvFile) {
    . (Resolve-Path -LiteralPath $EnvFile).Path
}

$python = (Resolve-Path -LiteralPath '.venv/Scripts/python.exe').Path
& $python -c "from urllib.parse import urlsplit; from app.core.config import settings; url=urlsplit(settings.database_url or ''); assert url.hostname in {'127.0.0.1','localhost','::1'} and url.path.strip('/'), 'Configure an isolated loopback PostgreSQL database first'"
if ($LASTEXITCODE -ne 0) {
    throw 'No isolated local database configured. See README.md.'
}

if (-not $WorkerOnly -and (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)) {
    throw "Port $Port is already in use. Use -WorkerOnly for an existing Web process started with the same configuration, or choose -Port."
}

if ($Migrate) {
    & $python -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) {
        throw 'Database migration failed. Web and Worker were not started.'
    }
}

if ($WorkerOnly) {
    & $python -m app.cli.worker
    exit $LASTEXITCODE
}

$logPath = Join-Path (Get-Location) '.local/dev-launch'
New-Item -Path $logPath -ItemType Directory -Force | Out-Null
$workerOptions = @{
    FilePath = $python
    ArgumentList = @('-m', 'app.cli.worker')
    WindowStyle = 'Hidden'
    PassThru = $true
    WorkingDirectory = (Get-Location).Path
    RedirectStandardOutput = Join-Path $logPath "worker-$Port.out.log"
    RedirectStandardError = Join-Path $logPath "worker-$Port.err.log"
}
$worker = Start-Process @workerOptions

try {
    if ($worker.WaitForExit(1200)) {
        throw "The Worker did not stay running. See .local/dev-launch/worker-$Port.err.log."
    }
    Write-Host "Web: http://127.0.0.1:$Port/index.html"
    Write-Host "Worker logs: $logPath"
    & $python -m uvicorn app.main:app --host 127.0.0.1 --port $Port
    $webExit = $LASTEXITCODE
} finally {
    if (-not $worker.HasExited) {
        & taskkill.exe /PID $worker.Id /T /F | Out-Null
    }
}
exit $webExit
