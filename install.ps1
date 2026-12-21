param(
    [switch]$Dev,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$SetupArgs = @()
)

$ErrorActionPreference = "Stop"
try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
    [Console]::InputEncoding  = [System.Text.UTF8Encoding]::new()
} catch {}
$env:PYTHONUTF8 = "1"

$InstallDev = $Dev.IsPresent
$ForwardArgs = @()
foreach ($a in $SetupArgs) {
    if ($a -eq "--dev") {
        $InstallDev = $true
    } else {
        $ForwardArgs += $a
    }
}
$InstallSpec = if ($InstallDev) { ".[dev]" } else { "." }
$NoGpu = $ForwardArgs -contains "--no-gpu"
$OfflineMode = $ForwardArgs -contains "--offline"

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RootDir

Write-Host "=== DocVault: Setup (Windows) ==="

$VenvDir = Join-Path $RootDir ".venv-win"
if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe")) -and (Test-Path (Join-Path $RootDir ".venv\Scripts\python.exe"))) {
    $VenvDir = Join-Path $RootDir ".venv"
}
$PyBin = Join-Path $VenvDir "Scripts\python.exe"

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][scriptblock]$Command,
        [string]$Description = "Command"
    )
    $global:LASTEXITCODE = 0
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw "$Description failed with exit code $LASTEXITCODE"
    }
}

function Resolve-SystemPython {
    foreach ($cmd in @(@("py", "-3.13"), @("py", "-3.12"), @("py", "-3.11"), @("py", "-3"), @("python"))) {
        try {
            $exe = $cmd[0]
            $prefix = @()
            if ($cmd.Count -gt 1) { $prefix = $cmd[1..($cmd.Count - 1)] }
            $ok = & $exe @prefix -c "import sqlite3, sys; c = sqlite3.connect(':memory:'); ok = sys.version_info >= (3, 11) and hasattr(c, 'enable_load_extension'); c.close(); print(sys.executable); raise SystemExit(0 if ok else 1)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ok) {
                return ($ok | Select-Object -First 1).Trim()
            }
        } catch {
        }
    }
    return $null
}

$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if ($OfflineMode) {
    if (-not (Test-Path $PyBin)) {
        Write-Error "Offline mode requires an existing virtual environment at $VenvDir."
        exit 1
    }
    Invoke-Checked -Description "Python 3.11+ / sqlite3 check" -Command {
        & $PyBin -c "import sqlite3, sys; c = sqlite3.connect(':memory:'); ok = sys.version_info >= (3, 11) and hasattr(c, 'enable_load_extension'); c.close(); raise SystemExit(0 if ok else 1)"
    }
    Invoke-Checked -Description "Offline import check (src)" -Command {
        & $PyBin -c "import src"
    }
    Write-Host "[offline] Using existing environment at $VenvDir; skipping package installs."
} elseif ($uvCmd) {
    if (-not (Test-Path $PyBin)) {
        try {
            Invoke-Checked -Description "uv venv (Python 3.11)" -Command { & uv venv $VenvDir --python 3.11 }
        } catch {
            try {
                Invoke-Checked -Description "uv venv (Python >=3.11)" -Command { & uv venv $VenvDir --python ">=3.11" }
            } catch {
                Invoke-Checked -Description "uv venv" -Command { & uv venv $VenvDir }
            }
        }
    }
    Invoke-Checked -Description "Python 3.11+ / sqlite3 check" -Command {
        & $PyBin -c "import sqlite3, sys; c = sqlite3.connect(':memory:'); ok = sys.version_info >= (3, 11) and hasattr(c, 'enable_load_extension'); c.close(); raise SystemExit(0 if ok else 1)"
    }
    Invoke-Checked -Description "uv pip install" -Command { & uv pip install -p $PyBin -e $InstallSpec }
} else {
    $SysPy = Resolve-SystemPython
    if (-not $SysPy) {
        Write-Error "Python 3.11+ with sqlite3.Connection.enable_load_extension support is required (or install uv package manager)."
        exit 1
    }
    if (-not (Test-Path $PyBin)) {
        Invoke-Checked -Description "python -m venv" -Command { & $SysPy -m venv $VenvDir }
    }
    Invoke-Checked -Description "Python 3.11+ / sqlite3 check" -Command {
        & $PyBin -c "import sqlite3, sys; c = sqlite3.connect(':memory:'); ok = sys.version_info >= (3, 11) and hasattr(c, 'enable_load_extension'); c.close(); raise SystemExit(0 if ok else 1)"
    }
    Invoke-Checked -Description "pip upgrade" -Command { & $PyBin -m pip install --upgrade pip }
    Invoke-Checked -Description "pip install" -Command { & $PyBin -m pip install -e $InstallSpec }
}

$DistIndex = Join-Path $RootDir "frontend\dist\index.html"
$PkgJson   = Join-Path $RootDir "frontend\package.json"
$npmCmd    = Get-Command npm -ErrorAction SilentlyContinue
if ((-not $OfflineMode) -and (-not (Test-Path $DistIndex)) -and (Test-Path $PkgJson) -and $npmCmd) {
    Write-Host "[UI] Building React frontend..."
    Push-Location (Join-Path $RootDir "frontend")
    try {
        Invoke-Checked -Description "npm install" -Command { & npm install }
        Invoke-Checked -Description "npm run build" -Command { & npm run build }
    } finally {
        Pop-Location
    }
}

if (-not $NoGpu -and -not $OfflineMode) {
    try {
        & $PyBin (Join-Path $RootDir "setup.py") --install-gpu
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "GPU runtime setup skipped; using CPU."
        }
    } catch {
        Write-Warning "GPU runtime setup skipped; using CPU: $_"
    }
}

Invoke-Checked -Description "setup.py" -Command { & $PyBin (Join-Path $RootDir "setup.py") --non-interactive @ForwardArgs }

if (-not $env:CI -and -not ($ForwardArgs -contains "--no-shortcut")) {
    try {
        Invoke-Checked -Description "create-shortcut" -Command { & $PyBin (Join-Path $RootDir "setup.py") --create-shortcut }
    } catch {
        Write-Warning "Could not create Desktop shortcut automatically: $_"
    }
}
