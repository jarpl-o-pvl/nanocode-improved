@echo off
title NanoCode installer
setlocal
where powershell >nul 2>nul
if errorlevel 1 (
  echo PowerShell not found. Install Python 3.10+ and run install.ps1 in PowerShell.
  pause
  exit /b 1
)
powershell -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/jarpl-o-pvl/nanocode-improved/main/install.ps1 | iex"
echo.
pause
