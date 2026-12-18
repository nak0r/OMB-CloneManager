@echo off
setlocal
cd /d "%~dp0"
where pythonw >nul 2>nul
if "%errorlevel%"=="0" (
  start "" pythonw "%~dp0clone_manager.py" %*
  exit /b 0
)
python "%~dp0clone_manager.py" %*
if errorlevel 1 pause
