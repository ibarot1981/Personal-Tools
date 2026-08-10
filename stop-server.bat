@echo off
setlocal
cd /d "%~dp0"

if not exist "data\server.pid" (
  echo No server PID file was found.
  exit /b 0
)

powershell -NoProfile -ExecutionPolicy Bypass -Command "$pidFile=Join-Path (Get-Location) 'data\server.pid'; $id=[int](Get-Content $pidFile); $p=Get-Process -Id $id -ErrorAction SilentlyContinue; if($p){Stop-Process -Id $id -Force; Write-Output 'Server stopped.'}else{Write-Output 'Server was not running.'}; Remove-Item -LiteralPath $pidFile -Force"
