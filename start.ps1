$ErrorActionPreference = "Stop"
try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
    [Console]::InputEncoding  = [System.Text.UTF8Encoding]::new()
} catch {}

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RootDir

$Candidates = @(
    (Join-Path $RootDir ".venv-win\Scripts\python.exe"),
    (Join-Path $RootDir ".venv\Scripts\python.exe")
)
$PyBin = $Candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $PyBin) {
    Write-Error "Virtual environment .venv-win not found. Run install.bat or install.ps1 first."
    exit 1
}

$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = $RootDir
$env:LITEPARSE_MODEL_DIR = Join-Path $RootDir "models\ocria-nano"

Write-Host "DocVault Web UI: http://127.0.0.1:8765"
$env:DOCVAULT_SUPERVISED = "1"
while ($true) {
    & $PyBin -m src.launcher @args
    $rc = $LASTEXITCODE
    if ($rc -eq 42) {
        Write-Host "[DocVault] Restarting server..."
        Start-Sleep -Milliseconds 500
        continue
    }
    exit $rc
}
