@echo off
setlocal
chcp 65001 >nul

set "CLI_MODE="
for %%A in (%*) do (
    if /i "%%~A"=="--list" set "CLI_MODE=1"
    if /i "%%~A"=="--export" set "CLI_MODE=1"
    if /i "%%~A"=="-h" set "CLI_MODE=1"
    if /i "%%~A"=="--help" set "CLI_MODE=1"
)

if defined CLI_MODE goto run_cli

pythonw -c "import sys, tkinter, sqlite3; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
if not errorlevel 1 (
    start "" pythonw "%~dp0zero_g_log.py" %*
    exit /b 0
)

pyw -3 -c "import sys, tkinter, sqlite3; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
if not errorlevel 1 (
    start "" pyw -3 "%~dp0zero_g_log.py" %*
    exit /b 0
)

:run_cli
python -c "import sys, tkinter, sqlite3; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
if not errorlevel 1 (
    if defined CLI_MODE (
        python "%~dp0zero_g_log.py" %*
        exit /b %errorlevel%
    )
    start "" python "%~dp0zero_g_log.py" %*
    exit /b 0
)

py -3 -c "import sys, tkinter, sqlite3; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
if not errorlevel 1 (
    if defined CLI_MODE (
        py -3 "%~dp0zero_g_log.py" %*
        exit /b %errorlevel%
    )
    start "" py -3 "%~dp0zero_g_log.py" %*
    exit /b 0
)

echo Python 3.9+ with tkinter and sqlite3 is required.
pause
exit /b 1
