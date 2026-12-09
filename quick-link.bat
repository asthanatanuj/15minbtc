@echo off
setlocal
cd /d "%~dp0"
title BTC Workspace - Free temporary HTTPS link
where py >nul 2>&1
if errorlevel 1 (
  python quick-link.py
) else (
  py -3 quick-link.py
)
pause
