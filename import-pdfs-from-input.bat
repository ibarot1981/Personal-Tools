@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo The app is not set up yet. Run setup.bat first.
  exit /b 1
)
echo Importing all new PDFs from input\ using the configured extractor...
".venv\Scripts\python.exe" app.py --import-input --no-server
if errorlevel 1 (
  echo PDF import did not complete. Ensure LM Studio is running, a vision model is loaded, and .env is configured.
  exit /b 1
)
echo PDF import complete. Run open-app.bat to review the entries.
