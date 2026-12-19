@echo off
setlocal EnableExtensions
title Uninstall Jarvis
set "APP=%LOCALAPPDATA%\Jarvis"

echo.
echo   This removes Jarvis, its settings and its shortcuts.
echo   (Python stays installed; other programs may use it.)
echo.
choice /C YN /M "  Remove Jarvis now"
if errorlevel 2 exit /b 0

if exist "%APP%\jarvis.pid" (
  for /f "usebackq delims=" %%p in ("%APP%\jarvis.pid") do taskkill /PID %%p /F >nul 2>&1
)
timeout /t 2 /nobreak >nul

for /f "usebackq delims=" %%d in (`powershell -NoProfile -Command "[Environment]::GetFolderPath('Startup')"`) do del "%%d\Jarvis.lnk" >nul 2>&1
for /f "usebackq delims=" %%d in (`powershell -NoProfile -Command "[Environment]::GetFolderPath('Desktop')"`) do (
  del "%%d\Jarvis.lnk" >nul 2>&1
  del "%%d\Jarvis Settings.lnk" >nul 2>&1
  del "%%d\Jarvis AI key.lnk" >nul 2>&1
)
for /f "usebackq delims=" %%d in (`powershell -NoProfile -Command "[Environment]::GetFolderPath('Programs')"`) do (
  del "%%d\Jarvis.lnk" >nul 2>&1
  del "%%d\Jarvis Settings.lnk" >nul 2>&1
  del "%%d\Jarvis AI key.lnk" >nul 2>&1
)

rmdir /s /q "%APP%" >nul 2>&1
echo.
echo   Jarvis has been removed.
echo.
pause
