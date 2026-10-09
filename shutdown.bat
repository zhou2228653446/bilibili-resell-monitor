@echo off
rem ============================================================
rem  Scheduled shutdown for the dashboard server
rem
rem  Run from Task Scheduler as the logged-in user, with "Run with
rem  highest privileges" so the token carries SE_SHUTDOWN_NAME.
rem  Without it shutdown.exe exits with code 1 and nothing happens.
rem
rem  Cancel window: shutdown /a
rem ============================================================
setlocal
cd /d "%~dp0"

if not exist "logs" mkdir "logs"
set "LOG=%~dp0logs\shutdown.log"

rem ------------------------------------------------------------
rem  Debounce guard.
rem  On 2026-10-08 this script logged 10593 lines in 3.5 minutes,
rem  timestamps 10ms apart -- far faster than any process can
rem  start, meaning the script was re-entering itself in a tight
rem  loop. Keying the guard on hour+minute caps that at one run per
rem  minute, so a stuck trigger can no longer flood the disk.
rem ------------------------------------------------------------
set "GUARD=%TEMP%\sd_shutdown.guard"
for /f "tokens=1,2 delims=:." %%a in ("%TIME%") do set "KEY=%%a%%b"
if exist "%GUARD%" set /p PREVKEY=<"%GUARD%"
if "%PREVKEY%"=="%KEY%" exit /b 0
> "%GUARD%" echo %KEY%

echo [%date% %time%] triggered >> "%LOG%"

shutdown /s /t 60 /c "BiliMonitor scheduled shutdown - cancel with: shutdown /a"
set "RC=%errorlevel%"

if "%RC%"=="0" (
  echo [%date% %time%] shutdown accepted, 60s countdown started >> "%LOG%"
) else (
  echo [%date% %time%] FAILED, error code %RC% >> "%LOG%"
  echo [%date% %time%] hint: needs "run with highest privileges" >> "%LOG%"
)

exit /b %RC%