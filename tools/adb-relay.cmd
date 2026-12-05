@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1
cd /d "%~dp0"

rem olliE adb relay - leave this window open on your PC while the headset
rem is plugged in (or same Wi-Fi with adb tcpip). it polls the repo for a
rem command list, runs every line against the headset via adb, and writes
rem the combined output to relay-out.txt next to this file.
rem
rem usage:
rem   adb-relay.cmd        - loop forever (new commands run automatically)
rem   adb-relay.cmd once   - run the current commands once and exit
rem
rem at startup it asks whether to install gilla on the headset.
rem answer Y, put gilla-mod-updated.apk (or gilla-mod.apk) next to this
rem script, or type the full path at the prompt. install is optional and
rem never blocks the command channel.
rem
rem when the window prints DONE, send relay-out.txt to olliE the same way
rem you send crash logs. that is the whole workflow.

set "URL=https://raw.githubusercontent.com/belopus445-source/11/arena/d5474938-11/tools/relay-cmds.txt"
set "MODE=%~1"
set "LASTVER="

where adb >nul 2>nul || (
  echo [relay] adb.exe not found in PATH.
  echo [relay] install platform-tools: https://developer.android.com/tools/releases/platform-tools
  echo [relay] and add it to PATH, then run this again.
  pause
  exit /b 1
)
where curl >nul 2>nul || (
  echo [relay] curl.exe not found - Windows 10+ has it built in, update or install curl.
  pause
  exit /b 1
)

echo ============================================
echo  olliE adb relay  -  headset command channel
echo ============================================
echo fetching commands from the repo, running them on the headset.
echo keep this window open; to stop, close it.

echo.
echo ============================================
echo  install step
echo ============================================
set "DOINSTALL="
set /p "DOINSTALL=install gilla on the headset now? [Y/N]: "
if /i not "%DOINSTALL%"=="Y" goto afterinstall

set "APKPATH="
set /p "APKPATH=apk path (enter = gilla-mod-updated.apk next to this script): "
if "%APKPATH%"=="" set "APKPATH=%~dp0gilla-mod-updated.apk"
if not exist "%APKPATH%" if exist "%~dp0gilla-mod.apk" set "APKPATH=%~dp0gilla-mod.apk"
if not exist "%APKPATH%" (
  echo [relay] apk not found next to this script.
  echo [relay] put gilla-mod-updated.apk or gilla-mod.apk next to adb-relay.cmd
  echo [relay] or rerun and type the full path. skipping install.
  goto afterinstall
)
echo [relay] installing %APKPATH% ... a big apk can take a minute.
adb install -r "%APKPATH%"
if errorlevel 1 (
  echo [relay] install FAILED - check the headset is awake + authorized for adb.
  echo [relay] continuing to the command channel anyway.
) else (
  echo [relay] install OK.
)

:afterinstall
:loop
curl -fsSL -o relay-cmds.txt "%URL%" 2>nul
if errorlevel 1 (
  echo [relay] fetch failed, retrying in 20s...
  timeout /t 20 /nobreak >nul
  goto loop
)
set "VER="
for /f "tokens=2" %%v in ('findstr /b /c:"#VER" relay-cmds.txt 2^>nul') do set "VER=%%v"
if "!VER!"=="" (
  echo [relay] command file has no #VER line - bad fetch, retrying in 20s...
  timeout /t 20 /nobreak >nul
  goto loop
)
if "!VER!"=="!LASTVER!" (
  if /i "!MODE!"=="once" (
    echo [relay] nothing new ^(v!VER! already ran^). exiting.
    exit /b 0
  )
  timeout /t 15 /nobreak >nul
  goto loop
)

echo(
echo ============================================
echo  running commands v!VER!  ^|  !DATE! !TIME!
echo  if this hangs gt 30s: check the headset is
echo  awake + authorized for adb on this PC
echo ============================================

rem build a runnable batch from the command list (comments stripped),
rem then execute it as one script so pipes/quotes work like normal cmd
(
  echo @echo on
  findstr /v /b /c:"#" /c:"::" relay-cmds.txt
  echo @echo off
) > relay-run.tmp.cmd

(
  echo ==== olliE relay output v!VER! ^| !DATE! !TIME! ====
  echo ==== host: %COMPUTERNAME% ^| user: %USERNAME% ====
  adb devices
  echo.
  call relay-run.tmp.cmd
) > relay-out.txt 2>&1
del relay-run.tmp.cmd >nul 2>&1

copy /y relay-out.txt "relay-out-v!VER!.txt" >nul 2>&1
rem auto-push output to GitHub (relay-data branch) so olliE reads it directly
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0relay-push.ps1"
echo(
echo ============================================
echo  DONE v!VER! - output saved to relay-out.txt
echo  if [push] printed OK - olliE reads it himself
echo  otherwise SEND relay-out.txt TO olliE manually
echo ============================================

set "LASTVER=!VER!"
if /i "!MODE!"=="once" exit /b 0
timeout /t 15 /nobreak >nul
goto loop
