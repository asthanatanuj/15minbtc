@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto missing
".venv\Scripts\python.exe" -c "import numpy, requests, sklearn, cryptography, tkinter" >nul
if errorlevel 1 goto dependencies
start "" ".venv\Scripts\pythonw.exe" -m btc15.desktop_recovery
exit /b 0
:missing
echo Run setup.bat first to install Python dependencies and train a model.
pause
exit /b 1
:dependencies
echo Run setup.bat to install or repair the project dependencies.
pause
exit /b 1
