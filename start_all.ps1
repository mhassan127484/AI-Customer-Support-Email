# Starts the app on this computer at http://localhost:8000
# The app checks the mailbox itself when ENABLE_POLLER=1, so no second program is needed.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = Join-Path $PSScriptRoot "venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    python -m venv venv
    if ($LASTEXITCODE -ne 0) { throw "Python 3.12 or newer is needed" }
}
& $python -m pip install --quiet --require-hashes -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "The packages could not be installed" }

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "A new .env file was made. Fill it in, then run this again."
    exit 1
}
& $python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
