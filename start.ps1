# ==============================================================================
# AstraQuant - PowerShell Start Script for Windows / DSH
# ==============================================================================
$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ScriptDir
$AppDir = Join-Path $ScriptDir "backend"

Write-Host "🚀 [AstraQuant] Initializing system environment..." -ForegroundColor Cyan

# 1. Environment variables
$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = "$AppDir;$AppDir\scripts;$env:PYTHONPATH"

# 2. Virtual environment check
$PythonExe = Join-Path $AppDir ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    Write-Host "❌ Error: Virtual environment backend/.venv not found. Run backend/deploy/install or python -m venv backend/.venv" -ForegroundColor Red
    exit 1
}

# 3. Create required runtime directories
foreach ($dir in @("data", "logs", "backups")) {
    $fullPath = Join-Path $AppDir $dir
    if (-not (Test-Path $fullPath)) {
        New-Item -ItemType Directory -Path $fullPath -Force | Out-Null
    }
}

# 4. Check or create .env (restrict NTFS ACL to current user)
$EnvFile = Join-Path $AppDir ".env"
$EnvExample = Join-Path $AppDir "env.example"
if (-not (Test-Path $EnvFile)) {
    if (Test-Path $EnvExample) {
        Write-Host "📝 Creating backend/.env from backend/env.example..." -ForegroundColor Yellow
        Copy-Item $EnvExample $EnvFile
        try {
            & icacls $EnvFile /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
        } catch {
            Write-Host "⚠️ Warning: Unable to restrict .env ACL automatically." -ForegroundColor Yellow
        }
    }
}

# 4.5 Fail-closed check for unmigrated legacy r20_* state
$MigrateScript = Join-Path $AppDir "scripts\migrate_r20_to_astra.py"
if (Test-Path $MigrateScript) {
    & $PythonExe $MigrateScript --check
    if ($LASTEXITCODE -ne 0) {
        Write-Host "❌ [Entrypoint] Pre-start migration check failed (exit code $LASTEXITCODE)." -ForegroundColor Red
        exit $LASTEXITCODE
    }
}

# 5. Initialize default instrument pool if not present
$PoolFile = Join-Path $AppDir "data\instrument_pool.json"
if (-not (Test-Path $PoolFile)) {
    Write-Host "📋 Initializing default instrument pool..." -ForegroundColor Yellow
    & $PythonExe -c "from scripts.instrument_pool import save_instruments, default_instruments_for; save_instruments(default_instruments_for())"
    if ($LASTEXITCODE -ne 0) {
        Write-Host "⚠️ Warning: Failed to initialize default instrument pool (exit code $LASTEXITCODE)." -ForegroundColor Yellow
    }
}
& $PythonExe -c "from astra_backend.strategy_migration import reconcile_deployed_strategy_release; reconcile_deployed_strategy_release()"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# 6. Launch Backend Engine (default loopback; set $env:ASTRA_HOST='0.0.0.0' explicitly if needed)
$BindHost = if ($env:ASTRA_HOST) { $env:ASTRA_HOST } else { "127.0.0.1" }
$BindPort = if ($env:ASTRA_PORT) { $env:ASTRA_PORT } else { "8080" }
Write-Host "✨ Launching AstraQuant on http://${BindHost}:${BindPort} ..." -ForegroundColor Green
Set-Location $AppDir
& $PythonExe -m uvicorn astra_backend.app:app --host $BindHost --port $BindPort --no-proxy-headers --timeout-keep-alive 75
