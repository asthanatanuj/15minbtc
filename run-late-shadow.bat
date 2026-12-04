@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Run setup.bat first.
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -m btc15.late_window_shadow
echo Started BTC15 [30, 90]s live depth shadow watcher.
echo View status at data\reports\late_window_shadow\live.html
exit /b 0
