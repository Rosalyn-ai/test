$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$backend = Join-Path $root 'zhitest/backend'
$frontend = Join-Path $root 'zhitest/frontend'
$python = (Resolve-Path (Join-Path $backend '.venv/Scripts/python.exe')).Path
$node = (Get-Command node.exe).Source
$vite = (Resolve-Path (Join-Path $frontend 'node_modules/vite/bin/vite.js')).Path
$logs = Join-Path $root '.runtime'
New-Item -ItemType Directory -Path $logs -Force | Out-Null

function Start-LocalService($name, $exe, $directory, $arguments) {
    Start-Process -FilePath $exe -ArgumentList $arguments -WorkingDirectory $directory -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logs "$name.stdout.log") `
        -RedirectStandardError (Join-Path $logs "$name.stderr.log")
}

function Wait-Http($url) {
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        curl.exe --noproxy '*' -fs --max-time 2 -o NUL $url
        if ($LASTEXITCODE -eq 0) { return }
        Start-Sleep -Milliseconds 500
    }
    throw "Health check failed for $url. See $logs."
}

function Test-Listening($port) {
    [bool](Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
}

# Backfill dependencies required by report exports and encrypted model settings.
& $python -c "import importlib.util, sys; sys.exit(any(importlib.util.find_spec(name) is None for name in ('reportlab', 'PIL', 'cryptography')))"
if ($LASTEXITCODE -ne 0) {
    & $python -m pip install -e $backend
    if ($LASTEXITCODE -ne 0) { throw 'Backend dependency installation failed.' }
}

if (-not (Test-Listening 5432)) {
    $postgres = Get-Service 'postgresql-x64-17' -ErrorAction SilentlyContinue
    if (-not $postgres) { throw 'Start the local PostgreSQL service on port 5432 first.' }
    Start-Service -InputObject $postgres
}

if (-not (Test-Listening 8000)) {
    Push-Location $backend
    try {
        & $python -m alembic upgrade head
        if ($LASTEXITCODE -ne 0) { throw 'Database migration failed.' }
    } finally {
        Pop-Location
    }
    Start-LocalService api $python $backend @('-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8000')
}
Wait-Http 'http://127.0.0.1:8000/api/v1/health'

if (-not (Test-Listening 8001)) {
    Start-LocalService sut $python $root @('demo/sut/main.py')
}
Wait-Http 'http://127.0.0.1:8001/health'

$worker = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | Where-Object {
    $_.CommandLine -like "*$python*" -and $_.CommandLine -match '\s-m\s+app\.worker(\s|$)'
}
if (-not $worker) {
    Start-LocalService worker $python $backend @('-m', 'app.worker')
}

if (-not (Test-Listening 5173)) {
    Start-LocalService frontend $node $frontend @('"' + $vite + '"', '--port', '5173', '--strictPort')
}
Wait-Http 'http://localhost:5173/'
Wait-Http 'http://localhost:5173/api/v1/health'
Write-Output 'ZhiTest is ready at http://localhost:5173/'
