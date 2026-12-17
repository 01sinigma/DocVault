@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo === Portable Document Harness: Setup (Windows) ===
if not exist "%CD%\data\logs" mkdir "%CD%\data\logs" 2>nul
set "INSTALL_LOG=%CD%\data\logs\install.log"
echo %DATE% %TIME% ^| INFO ^| install.bat ^| Setup started >> "%INSTALL_LOG%"
set "VENV_DIR=.venv-win"
set "OFFLINE_MODE=0"
set "PASS_ARGS="

for %%A in (%*) do (
    if "%%A"=="--offline" (
        set "OFFLINE_MODE=1"
        set "PASS_ARGS=!PASS_ARGS! --offline"
    ) else (
        set "PASS_ARGS=!PASS_ARGS! %%A"
    )
)

echo [1/5] Checking portable uv...
set "UV_BIN="
if exist "%CD%\vendor\uv\win-x64\uv.exe" set "UV_BIN=%CD%\vendor\uv\win-x64\uv.exe"
if not defined UV_BIN (
    where uv >nul 2>nul
    if %ERRORLEVEL%==0 set "UV_BIN=uv"
)
if not defined UV_BIN if "!OFFLINE_MODE!"=="0" (
    echo [env] Downloading portable uv for Windows...
    mkdir "%CD%\vendor\uv\win-x64" 2>nul
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Invoke-WebRequest -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile '%TEMP%\uv_win.zip'; Expand-Archive -Path '%TEMP%\uv_win.zip' -DestinationPath '%CD%\vendor\uv\win-x64' -Force"
    if exist "%CD%\vendor\uv\win-x64\uv.exe" set "UV_BIN=%CD%\vendor\uv\win-x64\uv.exe"
)

echo [2/5] Preparing Python 3.11...
set "PY_TARGET=3.11"
set "PY_ARCHIVE=%CD%\vendor\python\cpython-3.11-win-x64.tar.gz"
if exist "%PY_ARCHIVE%" (
    if not exist "%CD%\.python-win-x64\python\python.exe" (
        echo [env] Extracting standalone Python 3.11...
        mkdir "%CD%\.python-win-x64" 2>nul
        tar -xzf "%PY_ARCHIVE%" -C "%CD%\.python-win-x64"
    )
    if exist "%CD%\.python-win-x64\python\python.exe" set "PY_TARGET=%CD%\.python-win-x64\python\python.exe"
)

echo [3/5] Creating %VENV_DIR% and installing dependencies...
if defined UV_BIN (
    echo [env] Using !UV_BIN! to create %VENV_DIR% (Python: !PY_TARGET!^)...
    "!UV_BIN!" venv --clear --seed --link-mode copy %VENV_DIR% --python "!PY_TARGET!" || "!UV_BIN!" venv --clear --seed --link-mode copy %VENV_DIR%
    call %VENV_DIR%\Scripts\activate.bat
    if exist "wheelhouse\*.whl" (
        echo [env] Trying offline install from wheelhouse\ ...
        "!UV_BIN!" pip install --link-mode copy --offline --find-links="%CD%\wheelhouse" hatchling editables && "!UV_BIN!" pip install --link-mode copy --offline --find-links="%CD%\wheelhouse" --no-build-isolation -e .
        if errorlevel 1 (
            if "!OFFLINE_MODE!"=="0" (
                echo [env] Falling back to online install for missing Windows wheels...
                "!UV_BIN!" pip install --link-mode copy -e .
            ) else (
                exit /b 1
            )
        )
    ) else (
        "!UV_BIN!" pip install --link-mode copy -e .
    )
) else (
    echo [env] Using python -m venv %VENV_DIR% ...
    python -m venv %VENV_DIR%
    call %VENV_DIR%\Scripts\activate.bat
    if "!OFFLINE_MODE!"=="1" if exist "wheelhouse\*.whl" (
        echo [env] Offline install from wheelhouse\ ...
        python -m pip install --no-index --find-links="%CD%\wheelhouse" hatchling editables
        python -m pip install --no-index --find-links="%CD%\wheelhouse" --no-build-isolation -e .
    ) else (
        python -m pip install --upgrade pip
        python -m pip install -e .
    )
)

echo [4/5] Configuring models, database, INBOX_DROP_HERE/, and MCP configs...
set "LITEPARSE_MODEL_DIR=%CD%\models\ocria-nano"
python setup.py %PASS_ARGS%
if errorlevel 1 exit /b 1
echo [5/5] Setup completed! Log saved to data\logs\install.log
echo %DATE% %TIME% ^| INFO ^| install.bat ^| Setup completed >> "%INSTALL_LOG%"
if "!OFFLINE_MODE!"=="0" pause
