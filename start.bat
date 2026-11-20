@echo off
setlocal
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3.11 or newer, then run this file again.
  pause
  exit /b 1
)
python -c "import fastapi, uvicorn, duckdb, numpy, pandas, pyarrow, scipy, httpx, cryptography, pyotp, websocket" >nul 2>nul
if errorlevel 1 (
  echo Installing required packages...
  python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo Packages could not be installed. Check your internet connection and try again.
    pause
    exit /b 1
  )
)
if "%QT_PORT%"=="" set QT_PORT=8010
python -m app.main
pause
