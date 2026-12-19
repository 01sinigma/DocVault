$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
[Console]::InputEncoding  = [System.Text.UTF8Encoding]::new()
$env:PYTHONUTF8 = "1"

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RootDir

Write-Host "=== DocVault: Setup (Windows) ==="

$VenvDir = Join-Path $RootDir ".venv-win"
if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe")) -and (Test-Path (Join-Path $RootDir ".venv\Scripts\python.exe"))) {
    $VenvDir = Join-Path $RootDir ".venv"
}
$PyBin = Join-Path $VenvDir "Scripts\python.exe"

function Resolve-SystemPython {
    foreach ($cmd in @(@("py", "-3.11"), @("py", "-3.12"), @("py", "-3.10"), @("py", "-3"), @("python"))) {
        try {
            $exe = $cmd[0]
            $prefix = @()
            if ($cmd.Count -gt 1) { $prefix = $cmd[1..($cmd.Count - 1)] }
            $ok = & $exe @prefix -c "import sys; print(sys.executable); raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ok) {
                return ($ok | Select-Object -First 1).Trim()
            }
        } catch {
        }
    }
    return $null
}

$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if ($uvCmd) {
    if (-not (Test-Path $PyBin)) {
        try {
            & uv venv $VenvDir --python 3.11
        } catch {
            & uv venv $VenvDir
        }
    }
    & uv pip install -p $PyBin -e ".[dev]"
} else {
    $SysPy = Resolve-SystemPython
    if (-not $SysPy) {
        Write-Error "Python 3.10+ is required (or install uv package manager)."
        exit 1
    }
    if (-not (Test-Path $PyBin)) {
        & $SysPy -m venv $VenvDir
    }
    & $PyBin -m pip install --upgrade pip
    & $PyBin -m pip install -e ".[dev]"
}

$DistIndex = Join-Path $RootDir "frontend\dist\index.html"
$PkgJson   = Join-Path $RootDir "frontend\package.json"
$npmCmd    = Get-Command npm -ErrorAction SilentlyContinue
if ((-not (Test-Path $DistIndex)) -and (Test-Path $PkgJson) -and $npmCmd) {
    Write-Host "[UI] Building React frontend..."
    Push-Location (Join-Path $RootDir "frontend")
    try {
        & npm install
        & npm run build
    } finally {
        Pop-Location
    }
}

& $PyBin (Join-Path $RootDir "setup.py") --non-interactive @args
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if (-not $env:CI -and -not ($args -contains "--no-shortcut")) {
    try {
        & $PyBin (Join-Path $RootDir "setup.py") --create-shortcut | Out-Null
    } catch {
        Write-Warning "Could not create Desktop shortcut automatically."
    }
}
