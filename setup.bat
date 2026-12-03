@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" goto install
where py >nul 2>&1
if errorlevel 1 goto try_python
py -3 -m venv .venv
if errorlevel 1 goto failed
goto install
:try_python
python -m venv .venv
if errorlevel 1 goto failed
:install
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -u main.py setup
if errorlevel 1 goto failed
echo.
echo Ready. Open run.bat to start PAPER simulation. No real orders are placed.
pause
exit /b 0
:failed
echo.
echo Setup failed. Install Python 3.11 or newer and check the error above.
pause
exit /b 1
