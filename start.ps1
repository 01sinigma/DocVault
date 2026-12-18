$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
[Console]::InputEncoding  = [System.Text.UTF8Encoding]::new()

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RootDir

$Candidates = @(
    (Join-Path $RootDir ".venv-win\Scripts\python.exe"),
    (Join-Path $RootDir ".venv\Scripts\python.exe")
)
$PyBin = $Candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $PyBin) {
    Write-Error "Окружение .venv-win не найдено. Сначала запустите install.bat или install.ps1."
    exit 1
}

$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = $RootDir
$env:LITEPARSE_MODEL_DIR = Join-Path $RootDir "models\ocria-nano"

Write-Host "DocVault Web UI: http://127.0.0.1:8765"
& $PyBin -m src.launcher @args
exit $LASTEXITCODE
