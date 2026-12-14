@echo off
setlocal
echo ========================================
echo   Auto-Prompt Workflow Runner
echo   MyCircle Automation Suite
echo ========================================
echo.

cd /d "%~dp0" || exit /b 1

REM Prefer an active virtual environment, then a real Python from the Windows launcher.
set "RUNNER_PYTHON="
if defined VIRTUAL_ENV if exist "%VIRTUAL_ENV%\Scripts\python.exe" set "RUNNER_PYTHON=%VIRTUAL_ENV%\Scripts\python.exe"
if not defined RUNNER_PYTHON (
    for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do set "RUNNER_PYTHON=%%I"
)
if not defined RUNNER_PYTHON (
    for /f "delims=" %%I in ('python -c "import sys; print(sys.executable)" 2^>nul') do set "RUNNER_PYTHON=%%I"
)
if not defined RUNNER_PYTHON (
    echo ERROR: Python 3 could not start. Install Python from python.org and run this launcher again.
    pause
    exit /b 1
)

"%RUNNER_PYTHON%" -c "from playwright.sync_api import sync_playwright; from importlib.metadata import version; assert tuple(map(int, version('playwright').split('.')[:2])) >= (1, 60)" >nul 2>&1
if errorlevel 1 (
    echo WARNING: Playwright 1.60 or newer is required for signed-in Chrome attachment.
    echo Install it with this command and reopen the workflow runner:
    echo   "%RUNNER_PYTHON%" -m pip install "playwright>=1.60,<2.0"
    echo.
)

echo Starting Auto-Prompt Workflow GUI...
echo.
"%RUNNER_PYTHON%" auto_prompt_gui.py
set "RUNNER_EXIT=%errorlevel%"
if not "%RUNNER_EXIT%"=="0" (
    echo.
    echo GUI exited with errors. Check the output above.
    pause
)
exit /b %RUNNER_EXIT%
