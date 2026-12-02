@echo off
cd /d "%~dp0"

set "LOG_DIR=%~dp0logs"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

set "LOG_FILE=%LOG_DIR%\run_latest.log"
if not defined SERVER_HOST set "SERVER_HOST=127.0.0.1"
if not defined SERVER_PORT set "SERVER_PORT=8000"

echo ========================================================
echo  GOAT Panel - http://%SERVER_HOST%:%SERVER_PORT%
echo  Logs rediriges vers : %LOG_FILE%
echo ========================================================

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference='Continue'; & '.venv\Scripts\python.exe' -m uvicorn main:app --host '%SERVER_HOST%' --port '%SERVER_PORT%' --reload 2>&1 | ForEach-Object { $_.ToString() } | Tee-Object -FilePath '%LOG_FILE%'"

pause
