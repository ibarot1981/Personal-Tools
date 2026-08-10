@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo The app is not set up yet. Run setup.bat first.
  exit /b 1
)
if exist "data\server.pid" (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$id=[int](Get-Content 'data\server.pid'); if(Get-Process -Id $id -ErrorAction SilentlyContinue){exit 0}; exit 1"
  if not errorlevel 1 (
    echo Pocket Ledger is already running. Opening the UI...
    call open-app.bat
    exit /b 0
  )
  del /q "data\server.pid"
)

rem Only start the PDF flow when a complete local or cloud extractor is configured.
powershell -NoProfile -ExecutionPolicy Bypass -Command "$values=@{}; if(Test-Path '.env'){Get-Content '.env' | ForEach-Object {if($_ -match '^\s*([^#=]+)\s*=\s*(.*?)\s*$'){$values[$matches[1].Trim()]=$matches[2].Trim()}}}; $local=($values['EXTRACTOR_BASE_URL'] -and $values['EXTRACTOR_MODEL']); $cloud=($values['OPENAI_API_KEY']); if($local -or $cloud){exit 0}; exit 1"
if not errorlevel 1 (
  echo Extractor configured. Importing new PDFs from input\ before starting the UI...
  call import-pdfs-from-input.bat
  if errorlevel 1 echo PDF import was not completed. Starting the UI for manual or JSON review.
) else (
  echo No vision extractor configured. Skipping PDF import; JSON and manual review remain available.
)

if not exist "logs" mkdir "logs"
if not exist "data" mkdir "data"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$root=(Get-Location).Path; $python=Join-Path $root '.venv\Scripts\python.exe'; $out=Join-Path $root 'logs\server.out.log'; $err=Join-Path $root 'logs\server.err.log'; $proc=Start-Process -FilePath $python -ArgumentList @('app.py') -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err -PassThru; $proc.Id | Set-Content -NoNewline (Join-Path $root 'data\server.pid')"
if errorlevel 1 exit /b 1
echo Server started at http://127.0.0.1:5050
echo Logs: logs\server.out.log and logs\server.err.log
timeout /t 1 /nobreak >nul
call open-app.bat
