@echo off
rem ============================================================
rem  Scheduled shutdown for the dashboard server
rem
rem  !!! DO NOT CALL BARE "shutdown" IN THIS FILE !!!
rem
rem  This script is named shutdown.bat and sits in the working
rem  directory. cmd.exe searches the current directory BEFORE
rem  PATH, so a bare "shutdown" resolves to THIS script, not to
rem  C:/Windows/System32/shutdown.exe. Control then transfers to
rem  the child copy (batch files are not subroutines), the child
rem  exits at the debounce guard, and the parent never resumes --
rem  no shutdown is ever issued, and no result is logged.
rem
rem  That is why the task did nothing between 2026-10-05 and
rem  2026-10-17 while still "succeeding". Always use SHUTDOWN_EXE.
rem
rem  Cancel window: shutdown /a
rem  Manual test    : set SD_FORCE=1 then run this file
rem  Custom delay   : set SD_DELAY=180 (seconds, default 60)
rem ============================================================
setlocal

cd /d "%~dp0"
if not exist "logs" mkdir "logs"
set "LOG=%~dp0logs\shutdown.log"
set "SHUTDOWN_EXE=%SystemRoot%\System32\shutdown.exe"
set "DELAY=60"
if defined SD_DELAY set "DELAY=%SD_DELAY%"

if not exist "%SHUTDOWN_EXE%" (
  echo [%date% %time%] FAILED, %SHUTDOWN_EXE% not found >> "%LOG%"
  exit /b 1
)

rem ------------------------------------------------------------
rem  Time window. The task is a "turn the PC off at midnight"
rem  job, so anything outside 00:00-00:09 is a misfire.
rem  This matters: on 2026-10-17 the task was seen running at
rem  07:03 (right after resuming from hibernation). Without this
rem  guard a fixed script would power the machine off just after
rem  boot.
rem ------------------------------------------------------------
for /f "tokens=1,2 delims=:." %%a in ("%TIME%") do set "HH=%%a" & set "MM=%%b"
set "HH=%HH: =%"
if defined SD_FORCE goto :window_ok
if not "%HH%"=="0" (
  echo [%date% %time%] skipped, outside the 00:xx window >> "%LOG%"
  exit /b 0
)
:window_ok

rem ------------------------------------------------------------
rem  Debounce guard: same day + same minute runs only once.
rem  The date is part of the key on purpose -- keying on hour and
rem  minute alone meant the next day's 00:00 run always matched
rem  the previous day's entry and exited immediately.
rem ------------------------------------------------------------
set "GUARD=%TEMP%\sd_shutdown.guard"
for /f "tokens=1-3 delims=/.- " %%a in ("%DATE%") do set "DKEY=%%a%%b%%c"
set "KEY=%DKEY%-%HH%%MM%"
if exist "%GUARD%" set /p PREVKEY=<"%GUARD%"
if "%PREVKEY%"=="%KEY%" exit /b 0
> "%GUARD%" echo %KEY%

echo [%date% %time%] triggered >> "%LOG%"

"%SHUTDOWN_EXE%" /s /t %DELAY% /c "BiliMonitor scheduled shutdown - cancel with: shutdown /a" >> "%LOG%" 2>&1
set "RC=%errorlevel%"

if "%RC%"=="0" (
  echo [%date% %time%] shutdown accepted, %DELAY%s countdown started >> "%LOG%"
) else (
  echo [%date% %time%] FAILED, error code %RC% >> "%LOG%"
)

exit /b %RC%
