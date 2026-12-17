@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "VENV_DIR=.venv-win"
if not exist "%VENV_DIR%\Scripts\python.exe" (
    if exist ".venv\Scripts\python.exe" (
        set "VENV_DIR=.venv"
    ) else (
        echo .venv-win not found. Run install.bat first.
        pause
        exit /b 1
    )
)

call %VENV_DIR%\Scripts\activate.bat
set "LITEPARSE_MODEL_DIR=%CD%\models\ocria-nano"
set "PYTHONUTF8=1"
if not exist "%CD%\data\logs" mkdir "%CD%\data\logs" 2>nul

for /f "delims=" %%i in ('python -c "from src.config import HarnessConfig; print(HarnessConfig.load().active_llm_profile_name)"') do set ACTIVE_PROFILE=%%i

if "%ACTIVE_PROFILE%"=="local_gguf" (
    for /f "delims=" %%g in ('python -c "from src.config import HarnessConfig; c=HarnessConfig.load(); p=c.active_llm_profile; print(c.llm_dir / p['hf_filename'])"') do set GGUF_PATH=%%g
    set "LLAMA_BIN="
    if exist "models\llm\bin\win-x64\llama-server.exe" set "LLAMA_BIN=models\llm\bin\win-x64\llama-server.exe"
    if not defined LLAMA_BIN if exist "models\llm\llama-server-win.exe" set "LLAMA_BIN=models\llm\llama-server-win.exe"
    if not defined LLAMA_BIN if exist "models\llm\llama-server.exe" set "LLAMA_BIN=models\llm\llama-server.exe"
    if defined LLAMA_BIN if exist "!GGUF_PATH!" (
        echo [llm] Starting local llama-server with !GGUF_PATH! ...
        start "Harness-LLM" /min cmd /c ""!LLAMA_BIN!" -m "!GGUF_PATH!" --port 8080 -t 4 -c 8192 > data\logs\llama_server.log 2>&1"
    ) else (
        echo [llm] Note: active profile is local_gguf, place llama-server-win.exe in models\llm\
    )
)

echo [watch] Starting watcher for INBOX_DROP_HERE\ and data\inbox\ ...
start "Harness-Watcher" /min %VENV_DIR%\Scripts\python.exe -m src.ingest --watch

if not "%HARNESS_NO_BROWSER%"=="1" (
    start "" /b cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8765"
)

echo [ui] Starting Web UI at http://127.0.0.1:8765
%VENV_DIR%\Scripts\python.exe -m src.web_ui

echo [stop] Stopping background watcher and llama-server...
taskkill /FI "WINDOWTITLE eq Harness-Watcher*" /T /F >nul 2>nul
taskkill /FI "WINDOWTITLE eq Harness-LLM*" /T /F >nul 2>nul
echo [backup] Flushing SQLite WAL and creating backup...
%VENV_DIR%\Scripts\python.exe -m src.ingest --backup
