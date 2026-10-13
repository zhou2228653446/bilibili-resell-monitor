@echo off
setlocal
cd /d "%~dp0"

rem ============================================================
rem  HTTPS reverse proxy for the dashboard
rem
rem  Why: the ISP throttles home-broadband outbound "server"
rem  traffic (measured ~500KB/s here) but does not throttle
rem  ordinary HTTPS. Wrapping the dashboard in TLS makes the
rem  traffic indistinguishable from normal web browsing.
rem
rem  Double-click to run. Keep this window open - closing it
rem  stops the proxy.
rem ============================================================

set "PY=C:\Users\DDD\AppData\Local\Programs\Python\Python312\python.exe"
set "SCRIPT=%~dp0https-proxy\https_proxy.py"
set "LOGFILE=%~dp0https-proxy\proxy.log"

if not exist "%PY%" (
    echo [Error] python not found: %PY%
    pause
    exit /b 1
)

echo ============================================================
echo  HTTPS Proxy for Dashboard
echo ============================================================
echo   Listen  : 8443  (HTTPS)
echo   Upstream: http://127.0.0.1:8000
echo   Log     : %LOGFILE%
echo.
echo  Firewall: port 443 inbound must be allowed, otherwise
echo  external access fails. Run as Administrator:
echo    netsh advfirewall firewall add rule name="Bili HTTPS 443" dir=in action=allow protocol=TCP localport=443 profile=any
echo.

:loop
"%PY%" -u "%SCRIPT%" 8443 8000 >> "%LOGFILE%" 2>&1
echo [%DATE% %TIME%] proxy exited, restarting in 5s...
timeout /t 5 /nobreak >nul 2>&1
goto loop
