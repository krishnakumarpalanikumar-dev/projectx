@echo off
setlocal EnableExtensions

cd /d "%~dp0"
echo ============================================================
echo   TradeVision AI - Starting Quantitative Workstation
echo ============================================================

REM 1. Check if MetaTrader 5 is running; launch and wait 7s if not
tasklist /FI "IMAGENAME eq terminal64.exe" 2>NUL | find /I "terminal64.exe" >NUL
if errorlevel 1 (
    set "MT5_EXE="
    if exist "C:\Program Files\MetaTrader 5\terminal64.exe" (
        set "MT5_EXE=C:\Program Files\MetaTrader 5\terminal64.exe"
    ) else if exist "C:\Program Files\OctaFX MetaTrader 5\terminal64.exe" (
        set "MT5_EXE=C:\Program Files\OctaFX MetaTrader 5\terminal64.exe"
    ) else if exist "C:\Program Files\JustMarkets MT5\terminal64.exe" (
        set "MT5_EXE=C:\Program Files\JustMarkets MT5\terminal64.exe"
    ) else if exist "C:\Program Files (x86)\MetaTrader 5\terminal64.exe" (
        set "MT5_EXE=C:\Program Files (x86)\MetaTrader 5\terminal64.exe"
    )

    if defined MT5_EXE (
        echo [1/3] Launching MetaTrader 5: "%MT5_EXE%"
        start "" "%MT5_EXE%"
        echo       Waiting 7 seconds for broker login...
        timeout /t 7 /nobreak >NUL
    ) else (
        echo [1/3] MetaTrader 5 not found in standard install paths; starting with yfinance fallback.
    )
) else (
    echo [1/3] MetaTrader 5 ^(terminal64.exe^) is already running.
)

REM 2. Start FastAPI backend on port 8000 in a minimized window if not listening
netstat -ano | findstr /C:":8000 " | find /I "LISTENING" >NUL
if errorlevel 1 (
    echo [2/3] Starting FastAPI backend on http://127.0.0.1:8000 ...
    start "TradeVision FastAPI" /MIN /D "%~dp0" cmd /c "uvicorn backend.main:app --host 127.0.0.1 --port 8000"
) else (
    echo [2/3] FastAPI backend is already listening on port 8000.
)

REM 3. Start Vite frontend on port 3000 in a minimized window if not listening
netstat -ano | findstr /C:":3000 " | find /I "LISTENING" >NUL
if errorlevel 1 (
    echo [3/3] Starting Vite frontend on http://localhost:3000 ...
    start "TradeVision Vite" /MIN /D "%~dp0" cmd /c "npm run dev -- --port 3000"
) else (
    echo [3/3] Vite frontend is already listening on port 3000.
)

timeout /t 3 /nobreak >NUL
echo Opening http://localhost:3000 in your default browser...
start "" "http://localhost:3000"
echo TradeVision AI startup complete.
endlocal
