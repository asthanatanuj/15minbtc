@echo off
setlocal
cd /d "%~dp0"
title BTC Workspace - Public HTTPS setup
if not exist "%ProgramFiles%\Tailscale\tailscale.exe" (
  echo Install Tailscale and sign into its free Personal plan first.
  echo Official download: https://tailscale.com/download/windows
  echo Then run this file again. No paid plan or credit card is needed for Personal.
  pause
  exit /b 1
)
powershell.exe -NoProfile -File "%~dp0remote-access.ps1"
pause
