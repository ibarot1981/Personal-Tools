@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  py -3 -m venv .venv
  if errorlevel 1 (
    echo Failed to create the virtual environment. Install Python 3.11 or later, then run this file again.
    exit /b 1
  )
)

echo Installing application requirements...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 exit /b 1

if not exist ".env" copy ".env.example" ".env" >nul
echo.
echo Setup complete. Edit .env to configure LM Studio, then run start-server.bat.
