@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1
cd /d "%~dp0"

rem olliE pcwork relay - background channel for gilla-servers work.
rem double-click once, leave it running. it minimizes itself and stays
rem out of the way: olliE pushes command batteries to the repo, this
rem runs them on THIS pc quietly, and uploads the results so olliE
rem reads them himself. nothing to send manually.
rem
rem usage:
rem   pcwork-relay.cmd        - loop forever (self-minimized)
rem   pcwork-relay.cmd once   - run the current battery once and exit
rem
rem files used next to this script:
rem   pcwork-cmds.txt   - fetched from the repo (command battery)
rem   pcwork-out.txt    - output of the last battery (uploaded)
rem   gilla-servers.log - the program's own log (uploaded too)
rem   relay-token.txt   - github token for the upload (same file as the
rem                       old adb relay used). never sent anywhere but
rem                       api.github.com. without it uploads are skipped.
rem
rem CRASH PROTECTION: every battery runs in a child cmd process. a bad
rem line can only kill that child - this window keeps looping.

if defined PCWORK_MIN goto main
set PCWORK_MIN=1
start "" /min "%~f0" %*
exit /b

:main
set "URL=https://raw.githubusercontent.com/belopus445-source/11/arena/d5474938-11/tools/pcwork-cmds.txt"
set "MODE=%~1"
set "LASTVER="
set /a HEART=0

where curl >nul 2>nul || (
  echo [pcwork] curl.exe not found - Windows 10+ has it built in.
  pause
  exit /b 1
)

echo ============================================
echo  olliE pcwork relay - background work channel
echo  window is safe to leave in the tray. to stop, close it.
echo ============================================

:loop
curl -fsSL -o pcwork-cmds.txt "%URL%" 2>nul
if errorlevel 1 (
  timeout /t 20 /nobreak >nul
  goto loop
)
set "VER="
for /f "tokens=2" %%v in ('findstr /b /c:"#VER" pcwork-cmds.txt 2^>nul') do set "VER=%%v"
if "!VER!"=="" (
  timeout /t 20 /nobreak >nul
  goto loop
)

rem heartbeat every ~20 min so olliE can see the relay is alive
> pcwork-status.txt echo pcwork alive !DATE! !TIME! host %COMPUTERNAME% lastver=!LASTVER! seenver=!VER!
set /a HEART+=1
if !HEART! GEQ 60 (
  set /a HEART=0
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0pcwork-push.ps1" status
)

if "!VER!"=="!LASTVER!" (
  if /i "!MODE!"=="once" (
    echo [pcwork] nothing new ^(v!VER! already ran^). exiting.
    exit /b 0
  )
  timeout /t 20 /nobreak >nul
  goto loop
)

echo.
echo ============================================
echo  running battery v!VER!  ^|  !DATE! !TIME!
echo ============================================

rem build a runnable batch from the battery (comments stripped).
rem the list is DATA here - lines are copied, never parsed by this file.
(
  echo @echo on
  findstr /v /b /c:"#" /c:"::" pcwork-cmds.txt
  echo @echo off
) > pcwork-run.tmp.cmd

type nul > pcwork-out.txt
>> pcwork-out.txt echo ==== olliE pcwork output v!VER! ^| !DATE! !TIME! ====
>> pcwork-out.txt echo ==== host: %COMPUTERNAME% ^| user: %USERNAME% ^| dir: %~dp0 ====

rem CRASH PROTECTION: battery runs in a child cmd process.
if exist pcwork-run.tmp.cmd cmd /c pcwork-run.tmp.cmd >> pcwork-out.txt 2>&1

>> pcwork-out.txt echo ==== end v!VER! ====
del pcwork-run.tmp.cmd >nul 2>&1
copy /y pcwork-out.txt "pcwork-out-v!VER!.txt" >nul 2>&1

rem upload results to GitHub (relay-data branch) - olliE reads them himself
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0pcwork-push.ps1"
echo.
echo ============================================
echo  DONE v!VER! - results uploaded (or see pcwork-out.txt)
echo ============================================

set "LASTVER=!VER!"
if /i "!MODE!"=="once" exit /b 0
timeout /t 15 /nobreak >nul
goto loop
