@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto missing
".venv\Scripts\python.exe" -u main.py watch
pause
exit /b
:missing
echo Run setup.bat first.
pause
exit /b 1
