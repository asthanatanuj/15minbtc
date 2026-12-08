@echo off
setlocal
cd /d "%~dp0"
title BTC Workspace setup
if exist ".venv\Scripts\python.exe" goto install
where py >nul 2>&1
if errorlevel 1 goto python
py -3 -m venv .venv
if errorlevel 1 goto failed
goto install
:python
python -m venv .venv
if errorlevel 1 goto failed
:install
".venv\Scripts\python.exe" -c "import sys; assert sys.version_info >= (3,11), 'Python 3.11 or newer is required'"
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
echo.
echo Ready. Double-click run.bat to open BTC Workspace.
echo Use preview.bat for an offline synthetic preview.
echo Existing recordings and models are detected automatically in a Git worktree.
echo For optional model training, see APP_GUIDE.md.
pause
exit /b 0
:failed
echo.
echo Setup failed. Install Python 3.11 or newer and check the message above.
pause
exit /b 1
