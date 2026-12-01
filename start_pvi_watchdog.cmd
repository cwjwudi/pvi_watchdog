@echo off
chcp 65001 >nul
setlocal EnableExtensions

title PVI 6 Auto Watchdog

set "SCRIPT_DIR=%~dp0"
set "PYTHONUTF8=1"

rem ===== Default settings (editable) =====
set "PVI_BIN=C:\Program Files (x86)\BRAutomation\PVI6\Bin"
set "MAX_MINUTES=115"
set "INTERVAL=10"
rem =======================================

set "CLI_MODE=0"
for %%A in (%*) do (
    if /I "%%~A"=="--cli" set "CLI_MODE=1"
    if /I "%%~A"=="--status" set "CLI_MODE=1"
    if /I "%%~A"=="--restart-now" set "CLI_MODE=1"
    if /I "%%~A"=="-h" set "CLI_MODE=1"
    if /I "%%~A"=="--help" set "CLI_MODE=1"
)

set "PY_CMD="
where python >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python"
) else (
    where py >nul 2>&1
    if not errorlevel 1 (
        set "PY_CMD=py -3"
    )
)

set "PYW_CMD="
where pythonw >nul 2>&1
if not errorlevel 1 (
    set "PYW_CMD=pythonw"
) else (
    where pyw >nul 2>&1
    if not errorlevel 1 (
        set "PYW_CMD=pyw -3"
    )
)

if "%CLI_MODE%"=="1" goto :cli_mode

if defined PYW_CMD (
    start "" %PYW_CMD% "%SCRIPT_DIR%pvi_watchdog.py" --gui --pvi-bin "%PVI_BIN%" --max-minutes %MAX_MINUTES% --interval %INTERVAL% %*
    exit /b 0
)

if defined PY_CMD (
    %PY_CMD% "%SCRIPT_DIR%pvi_watchdog.py" --gui --pvi-bin "%PVI_BIN%" --max-minutes %MAX_MINUTES% --interval %INTERVAL% %*
    exit /b %ERRORLEVEL%
)

echo [ERROR] Python 3 not found in PATH.
pause
exit /b 1

:cli_mode
if not defined PY_CMD (
    echo [ERROR] Python 3 not found in PATH.
    if "%~1"=="" pause
    exit /b 1
)
%PY_CMD% "%SCRIPT_DIR%pvi_watchdog.py" --pvi-bin "%PVI_BIN%" --max-minutes %MAX_MINUTES% --interval %INTERVAL% %*
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Watchdog exited with code %EXIT_CODE%.
    if "%~1"=="" pause
)
exit /b %EXIT_CODE%
