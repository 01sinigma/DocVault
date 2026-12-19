@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
set "RC=%ERRORLEVEL%"
if errorlevel 1 (
    echo.
    echo [DocVault] Setup failed with exit code %RC%.
    if "%CI%"=="" pause
)
exit /b %RC%
