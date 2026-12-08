@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Run setup.bat first.
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -B -m btc15.terminal_chart --port 8765
ping -n 6 127.0.0.1 >nul
start "" "http://127.0.0.1:8765/"
exit /b 0
