@echo off
setlocal EnableExtensions
title Installing Jarvis
color 0B
cd /d "%~dp0"

set "SRC=%~dp0"
set "APP=%LOCALAPPDATA%\Jarvis"
set "PYDIR=%LOCALAPPDATA%\Programs\Python\Python312"
set "PY=%PYDIR%\python.exe"
set "PYURL=https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe"
set "PYSETUP=%TEMP%\jarvis-python-setup.exe"

echo.
echo   ============================================
echo         J . A . R . V . I . S .   setup
echo   ============================================
echo.
echo   This takes about 5 to 10 minutes. Keep the internet on.
echo.

if not exist "%SRC%jarvis\jarvis.py" goto :not_extracted

rem ---- 1. Python ------------------------------------------------------
echo   [1/4] Checking Python...
if exist "%PY%" goto :have_python
echo   Downloading Python 3.12 - about 25 MB...
curl.exe -L --fail --silent --show-error -o "%PYSETUP%" "%PYURL%"
if errorlevel 1 goto :fail_download
echo   Installing Python - a Windows pop-up may ask for permission, click Yes...
"%PYSETUP%" /quiet InstallAllUsers=0 PrependPath=0 Include_launcher=0 Include_test=0 Include_doc=0 Shortcuts=0 AssociateFiles=0
del "%PYSETUP%" >nul 2>&1
if not exist "%PY%" goto :fail_python
:have_python
echo   Python is ready.

rem ---- 2. Copy Jarvis ------------------------------------------------
echo   [2/4] Copying Jarvis to its home folder...
if exist "%APP%\jarvis.pid" (
  for /f "usebackq delims=" %%p in ("%APP%\jarvis.pid") do taskkill /PID %%p /F >nul 2>&1
  del "%APP%\jarvis.pid" >nul 2>&1
)
if not exist "%APP%" mkdir "%APP%"
xcopy "%SRC%jarvis" "%APP%\jarvis\" /E /I /Y /Q >nul
if errorlevel 1 goto :fail_copy

rem ---- 3. Libraries --------------------------------------------------
echo   [3/4] Installing Jarvis's voice and hearing parts - this is the slow bit...
if not exist "%APP%\venv\Scripts\python.exe" "%PY%" -m venv "%APP%\venv"
if not exist "%APP%\venv\Scripts\python.exe" goto :fail_venv
"%APP%\venv\Scripts\python.exe" -m pip install --upgrade pip --quiet --disable-pip-version-check
"%APP%\venv\Scripts\python.exe" -m pip install -r "%APP%\jarvis\requirements.txt" --quiet --disable-pip-version-check
if errorlevel 1 goto :fail_pip
rem The sharper hearing (Whisper) is installed in step 4, with retries and a clear result line.

rem ---- 4. Speech model + shortcuts -----------------------------------
echo   [4/4] Setting up hearing and shortcuts...
"%APP%\venv\Scripts\python.exe" "%APP%\jarvis\setup_helper.py" install
if errorlevel 1 goto :fail_helper

echo.
echo   ============================================
echo     All done. Jarvis is starting now.
echo   ============================================
echo.
echo   Look for the round blue icon near the clock, bottom right.
echo   It may be hidden under the little ^^ arrow.
echo.
echo   Say:  "Hey Jarvis!"
echo   Jarvis stays quiet until you say it.
echo   To let it answer anything, add a ChatGPT, Claude or free Gemini key:
echo   see "READ ME FIRST" in this folder.
echo.
start "" "%APP%\venv\Scripts\pythonw.exe" "%APP%\jarvis\jarvis.py"
echo   You can close this window.
pause
exit /b 0

:not_extracted
echo   Please unzip the Jarvis folder first:
echo   right-click the zip file, choose "Extract All", then run
echo   "Install Jarvis" from the new folder.
goto :end_fail

:fail_download
echo   Could not download Python. Check the internet and run this again.
goto :end_fail

:fail_python
echo   Python did not install. Run this file again and click Yes on any pop-up.
goto :end_fail

:fail_copy
echo   Could not copy files to %APP%.
goto :end_fail

:fail_venv
echo   Could not set up Jarvis's private Python space.
goto :end_fail

:fail_pip
echo   Could not download Jarvis's parts. Check the internet and run this again.
goto :end_fail

:fail_helper
echo   Could not download the speech model or make shortcuts. Check the internet and run this again.
goto :end_fail

:end_fail
echo.
echo   Nothing is broken - you can simply run "Install Jarvis" again.
echo.
pause
exit /b 1
