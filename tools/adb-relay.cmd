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
rem CRASH PROTECTION: the battery runs in a child cmd process. a bad line
rem inside the command list can only kill that child - this window keeps
rem looping no matter what. (v51 died to a mangled powershell line.)
rem
rem at startup it asks whether to install gilla on the headset.
rem answer Y and it swaps the merged libmain.so + classes2.dex into your
rem local gilla-mod.apk (gilla-update.exe, about 150KB of downloads) and
rem installs the result. only the very first run downloads the full
rem 700MB apk - every later round is delta. install is optional and
rem never blocks the command channel.
rem
rem the window prints EVERY command's output live while it runs
rem (a tail follows relay-out.txt right in this console) - you can watch
rem the whole battery go by. when the window prints DONE, the output has
rem already been pushed to olliE automatically.

set "URL=https://raw.githubusercontent.com/belopus445-source/11/arena/d5474938-11/tools/relay-cmds.txt"
set "APK_URL=https://github.com/belopus445-source/11/releases/download/mod-menu-v1/gilla-mod.apk"
set "PAY1_URL=https://raw.githubusercontent.com/belopus445-source/11/arena/d5474938-11/updates/libmain.so"
set "PAY2_URL=https://raw.githubusercontent.com/belopus445-source/11/arena/d5474938-11/updates/classes2.dex"
set "UPD_URL=https://raw.githubusercontent.com/belopus445-source/11/arena/d5474938-11/tools/gilla-update.exe"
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

rem always rebuild the delta - a stale gilla-mod-updated.apk would carry
rem old payload bytes into the headset.

rem delta route: swap the merged payload into a local full apk, ~150KB of traffic
set "BASEAPK=%~dp0gilla-mod.apk"
if not exist "%BASEAPK%" if exist "%~dp0relay-apk-path.txt" set /p BASEAPK=<"%~dp0relay-apk-path.txt"
if not exist "%BASEAPK%" (
  echo [relay] no local gilla-mod.apk found.
  echo [relay] the big download is needed only ONCE - later rounds are about 150KB.
  set /p "BASEAPK=full path to your gilla-mod.apk (enter = download it from GitHub): "
)
if not exist "%BASEAPK%" goto fullinstall
echo [relay] fetching gilla-update.exe ^(about 93KB^) - always fresh so fixes land
curl -fL --retry 3 -o "%~dp0gilla-update.exe" "%UPD_URL%"
if not exist "%~dp0gilla-update.exe" goto fullinstall
echo [relay] fetching merged payload ^(libmain.so + classes2.dex, about 135KB^) ...
if not exist "%~dp0updates" mkdir "%~dp0updates"
curl -fL --retry 3 -o "%~dp0updates\libmain.so" "%PAY1_URL%"
if errorlevel 1 (
  echo [relay] libmain.so download failed.
  goto fullinstall
)
curl -fL --retry 3 -o "%~dp0updates\classes2.dex" "%PAY2_URL%"
if errorlevel 1 (
  echo [relay] classes2.dex download failed.
  goto fullinstall
)
echo [relay] rebuilding apk with the merged payload ^(about 20 seconds^) ...
"%~dp0gilla-update.exe" "%BASEAPK%" "%~dp0updates" "%~dp0gilla-mod-updated.apk"
if errorlevel 1 (
  echo [relay] rebuild FAILED - falling back to the full download.
  goto fullinstall
)
echo %BASEAPK%>"%~dp0relay-apk-path.txt"
set "APKPATH=%~dp0gilla-mod-updated.apk"
goto doinstall

:fullinstall
echo [relay] downloading gilla-mod.apk from the GitHub release ^(about 700MB^).
echo [relay] future rounds will be delta - about 150KB each.
curl -fL --retry 3 -# -o "%~dp0gilla-mod.apk" "%APK_URL%"
if errorlevel 1 (
  echo [relay] download FAILED - check the internet connection and retry.
  echo [relay] continuing to the command channel anyway.
  goto afterinstall
)
set "APKPATH=%~dp0gilla-mod.apk"

:doinstall
echo [relay] installing %APKPATH% ... a big apk can take a minute.
rem our build is re-signed, so an older copy with a different signature
rem blocks every update - clear it first. game progress lives on the server.
adb uninstall com.playgilla.gilla
rem -i tags the install as store-delivered: the game gates on the installer
rem name (NOT INSTALLED FROM THE STORE / code NUR). falls back to plain.
adb install -r -i com.oculus.horizon "%APKPATH%"
if errorlevel 1 (
  echo [relay] store-installer tag rejected - retrying plain install.
  adb install -r "%APKPATH%"
)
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

rem build a runnable batch from the command list (comments stripped).
rem the list is DATA here - its lines are copied, never parsed by this file.
(
  echo @echo on
  findstr /v /b /c:"#" /c:"::" relay-cmds.txt
  echo @echo off
) > relay-run.tmp.cmd

rem fresh output file + live tail: the window shows every command and its
rem output as it runs, while relay-out.txt keeps the exact same bytes
rem (UTF-8) for the auto-push. the tailer exits on the end marker.
type nul > relay-out.txt
echo [relay] live tail on - watch this window during the run
start "" /b powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-Content -Wait -Encoding UTF8 .\relay-out.txt | ForEach-Object { Write-Host $_; if ($_ -like '*live-tail-end*') { exit 0 } }"

>> relay-out.txt echo ==== olliE relay output v!VER! ^| !DATE! !TIME! ====
>> relay-out.txt echo ==== host: %COMPUTERNAME% ^| user: %USERNAME% ====
adb devices >> relay-out.txt 2>&1
echo( >> relay-out.txt

rem CRASH PROTECTION: the battery runs in a child cmd process. a parse
rem error, exit, or crash inside it can never take this window down.
if exist relay-run.tmp.cmd cmd /c relay-run.tmp.cmd >> relay-out.txt 2>&1

>> relay-out.txt echo ==== live-tail-end ====
timeout /t 2 /nobreak >nul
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
