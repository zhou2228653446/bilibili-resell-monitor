@echo off
rem ============================================================
rem  Scheduled shutdown for the dashboard server
rem
rem  IMPORTANT: the task MUST run with "Run with highest
rem  privileges" enabled. Without it the task gets a filtered
rem  token that lacks SE_SHUTDOWN_NAME, shutdown.exe fails with
rem  error code 1, and the console window just flashes once.
rem
rem  Cancel window: shutdown /a
rem ============================================================
setlocal
cd /d "%~dp0"

if not exist "logs" mkdir "logs"
set "LOG=%~dp0logs\shutdown.log"

echo [%date% %time%] triggered >> "%LOG%"

shutdown /s /t 60 /c "BiliMonitor scheduled shutdown - cancel with: shutdown /a"
set "RC=%errorlevel%"

if "%RC%"=="0" (
  echo [%date% %time%] shutdown accepted, 60s countdown started >> "%LOG%"
) else (
  echo [%date% %time%] FAILED, error code %RC% >> "%LOG%"
  echo [%date% %time%] hint: check the task is set to run with highest privileges >> "%LOG%"
)

exit /b %RC%
