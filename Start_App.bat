@echo off
setlocal EnableExtensions
title Auto Compare Video Server
set "APP_DIR=%~dp0"
if not exist "%APP_DIR%server.py" set "APP_DIR=%~dp0webapp\"
if not exist "%APP_DIR%server.py" (
    echo [Web] LOI: Khong tim thay server.py tai "%APP_DIR%".
    pause
    exit /b 1
)
cd /d "%APP_DIR%"

if not defined FLOWKIT_HOME set "FLOWKIT_HOME=D:\Clone Repository\flowkit-main\flowkit-main"
if not defined FLOWKIT_PYTHON set "FLOWKIT_PYTHON=python"
if not defined WEBAPP_PYTHON set "WEBAPP_PYTHON=python"

set "APP_LOG_DIR=%APP_DIR%logs"
if not exist "%APP_LOG_DIR%" mkdir "%APP_LOG_DIR%"

echo ===================================================
echo   Auto Compare Video - Dang khoi dong...
echo   Vui long KHONG tat cua so nay khi dang dung app.
echo ===================================================
echo.

call :flowkit_is_healthy
if not errorlevel 1 (
    echo [Flowkit] Agent da san sang tai cong 8100. Bo qua khoi dong trung.
    goto start_webapp
)

call :flowkit_port_is_open
if not errorlevel 1 (
    echo [Flowkit] CANH BAO: Cong 8100 dang bi chiem nhung /health khong san sang.
    echo [Flowkit] Khong khoi dong them agent de tranh xung dot cong.
    echo [Flowkit] Hay kiem tra %APP_LOG_DIR%\flowkit-agent.err.log
    goto start_webapp
)

if not exist "%FLOWKIT_HOME%\agent\main.py" (
    echo [Flowkit] CANH BAO: Khong tim thay "%FLOWKIT_HOME%\agent\main.py".
    echo [Flowkit] Dat bien FLOWKIT_HOME tro toi thu muc goc cua Flowkit.
    goto start_webapp
)

echo [Flowkit] Dang khoi dong agent tu "%FLOWKIT_HOME%"...
start "Flowkit Agent" /b /d "%FLOWKIT_HOME%" "%FLOWKIT_PYTHON%" -m agent.main 1>>"%APP_LOG_DIR%\flowkit-agent.log" 2>>"%APP_LOG_DIR%\flowkit-agent.err.log"

for /l %%I in (1,1,15) do (
    call :flowkit_is_healthy
    if not errorlevel 1 goto flowkit_ready
    timeout /t 1 /nobreak >nul
)
echo [Flowkit] CANH BAO: Agent chua san sang sau 15 giay.
echo [Flowkit] Xem log: "%APP_LOG_DIR%\flowkit-agent.err.log"
goto start_webapp

:flowkit_ready
echo [Flowkit] Agent da san sang tai http://127.0.0.1:8100/health

:start_webapp
echo.
echo [Web] Dang khoi dong server...
echo.
"%WEBAPP_PYTHON%" server.py
echo.
echo === Server da dung. Nhan phim bat ky de dong. ===
pause
exit /b

:flowkit_is_healthy
powershell -NoProfile -Command "try { $response = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8100/health' -TimeoutSec 2; if ($response.StatusCode -ge 200 -and $response.StatusCode -lt 300) { exit 0 }; exit 1 } catch { exit 1 }" >nul 2>&1
exit /b %errorlevel%

:flowkit_port_is_open
powershell -NoProfile -Command "$client = New-Object System.Net.Sockets.TcpClient; try { $client.Connect('127.0.0.1', 8100); exit 0 } catch { exit 1 } finally { $client.Dispose() }" >nul 2>&1
exit /b %errorlevel%
