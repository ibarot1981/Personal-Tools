@echo off
setlocal
cd /d "%~dp0"

if "%~1"=="" (
  echo Usage: import-json.bat "C:\path\to\extraction.json"
  exit /b 2
)
if not exist ".venv\Scripts\python.exe" (
  echo The app is not set up yet. Run setup.bat first.
  exit /b 1
)
".venv\Scripts\python.exe" app.py --import-json "%~f1" --no-server
if errorlevel 1 exit /b 1
echo JSON import complete. Run open-app.bat to review the entries.
