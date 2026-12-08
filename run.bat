@echo off
setlocal
cd /d "%~dp0"
title BTC Workspace
if exist ".venv\Scripts\python.exe" goto local
where py >nul 2>&1
if errorlevel 1 goto python
py -3 launch.py %*
goto done
:local
".venv\Scripts\python.exe" launch.py %*
goto done
:python
python launch.py %*
:done
if errorlevel 1 pause
