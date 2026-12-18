@echo off
setlocal EnableExtensions
cd /d "%~dp0"

REM Build a standalone, windowed OpenMultiBoxingCloneManager.exe
REM (single file, no Python install needed on the target machine).
REM Requires: Python 3.9+ on PATH (PyInstaller is installed into a
REM throwaway virtual environment in .venv-build).
REM
REM The build itself runs in a fresh folder under %TEMP% and the exe
REM is copied into dist\ afterwards.  Building in %TEMP% avoids
REM file-lock problems with the old build\ folder when this project
REM lives in a synced folder (e.g. Google Drive) - PyInstaller's
REM --clean step otherwise fails deleting locked build files.

where python >nul 2>nul
if errorlevel 1 goto :no_python

tasklist /FI "IMAGENAME eq OpenMultiBoxingCloneManager.exe" 2>nul | find /I "OpenMultiBoxingCloneManager.exe" >nul
if errorlevel 1 goto :not_running
echo WARNING: OpenMultiBoxingCloneManager.exe is currently running.
echo Close it before using the rebuilt exe - a running exe cannot
echo be replaced on disk.
:not_running

if not exist ".venv-build\Scripts\python.exe" (
    echo Creating build virtual environment in .venv-build ...
    python -m venv .venv-build || goto :fail
)
set "PY=.venv-build\Scripts\python.exe"

echo Installing PyInstaller ...
"%PY%" -m pip install --upgrade pip "pyinstaller>=6,<7" || goto :fail

REM Best effort: clear the old project build folder if it is not locked.
if exist build rmdir /s /q build >nul 2>nul

set "BUILD_TMP=%TEMP%\OMBCloneManager-build-%RANDOM%-%RANDOM%"
echo Building OpenMultiBoxingCloneManager.exe in %BUILD_TMP% ...
"%PY%" -m PyInstaller --noconfirm --onefile --windowed ^
    --name OpenMultiBoxingCloneManager ^
    --workpath "%BUILD_TMP%\work" --distpath "%BUILD_TMP%\dist" ^
    clone_manager.py || goto :fail

if not exist dist mkdir dist
copy /Y "%BUILD_TMP%\dist\OpenMultiBoxingCloneManager.exe" "dist\OpenMultiBoxingCloneManager.exe" >nul || goto :fail_copy
rmdir /s /q "%BUILD_TMP%" >nul 2>nul

echo.
echo Built: %~dp0dist\OpenMultiBoxingCloneManager.exe
echo Keep the exe in a writable folder - settings, undo history and
echo delete-backups are stored in clone_manager_* files/folder
echo next to the exe.
pause
exit /b 0

:no_python
echo ERROR: python was not found on PATH. Install Python 3.9+ from
echo python.org, tick "Add python.exe to PATH", then run this again.
pause
exit /b 1

:fail_copy
echo.
echo ERROR: could not copy the new exe into dist\.
echo The manager is probably still running from dist\ - close it,
echo then run build_exe.bat again.
pause
exit /b 1

:fail
echo.
echo Build FAILED - see the errors above.
pause
exit /b 1
