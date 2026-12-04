@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1
cd /d "%~dp0"

rem olliE install+test - one click: download the release, verify sha256,
rem install on the headset, launch it, wait, screenshot, capture logs,
rem write a verdict. send test-out.txt + test-screen.png back to olliE.
rem
rem the 700MB apk is cached next to this script: if the hash already
rem matches the current release, nothing is re-downloaded.

set "URL=https://github.com/belopus445-source/11/releases/download/mod-menu-v1/gilla-mod.apk"
set "SHAURL=https://raw.githubusercontent.com/belopus445-source/11/arena/d5474938-11/tools/release-sha.txt"
set "PKG=com.playgilla.gilla"
set "ACTIVITY=com.playgilla.gilla/com.modmenu.ModActivity"
set "APK=gilla-mod.apk"

for %%C in (adb curl powershell) do (
  where %%C >nul 2>nul || (
    echo [t] %%C not found in PATH - install it first.
    pause
    exit /b 1
  )
)

echo ============================================
echo  olliE install+test
echo ============================================

rem --- what the current release should hash to (updated with every build) ---
curl -fsSL -o release-sha.txt "%SHAURL%" || (
  echo [t] cannot fetch release-sha.txt - check internet
  pause
  exit /b 1
)
set /p WANTSHA=<release-sha.txt
echo [t] expected sha256: !WANTSHA!

rem --- reuse the local download when it is the right build ---
set "NEEDDL=1"
if exist "%APK%" (
  for /f "delims=" %%H in ('powershell -NoProfile -Command "(Get-FileHash -Algorithm SHA256 -LiteralPath '%APK%').Hash.ToLower()"') do set "HAVESHA=%%H"
  if /i "!HAVESHA!"=="!WANTSHA!" (
    echo [t] local !APK! already matches - no re-download
    set "NEEDDL=0"
  ) else (
    echo [t] local file is a different build - re-downloading
  )
)

if "!NEEDDL!"=="1" (
  if exist "%APK%" del /f "%APK%"
  echo [t] downloading !URL!
  echo [t] ^(~700MB, first run takes a while^)
  curl -fL --retry 3 -o "%APK%" "%URL%" || (
    echo [t] download FAILED
    pause
    exit /b 1
  )
  for /f "delims=" %%H in ('powershell -NoProfile -Command "(Get-FileHash -Algorithm SHA256 -LiteralPath '%APK%').Hash.ToLower()"') do set "HAVESHA=%%H"
  if /i not "!HAVESHA!"=="!WANTSHA!" (
    echo [t] sha256 MISMATCH after download
    echo [t]   got      : !HAVESHA!
    echo [t]   expected : !WANTSHA!
    del /f "%APK%"
    pause
    exit /b 1
  )
)
echo [t] sha256 OK

rem --- install ---
adb wait-for-device
echo [t] removing old install...
adb uninstall %PKG% >nul 2>&1
echo [t] installing ^(700MB, a minute or two^)...
adb install -r -g "%APK%" > install-log.txt 2>&1
findstr /c:"Success" install-log.txt >nul || (
  echo [t] INSTALL FAILED - full output:
  type install-log.txt
  pause
  exit /b 1
)
echo [t] install ok

rem --- launch and watch it ---
adb logcat -c
adb shell am force-stop %PKG%
echo [t] launching %ACTIVITY% ...
adb shell am start -W -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -n %ACTIVITY% > launch-log.txt 2>&1
type launch-log.txt
echo [t] running 25s - put the headset on, look what is on screen
timeout /t 25 /nobreak >nul

rem --- collect ---
adb exec-out screencap -p > test-screen.png
adb shell pidof %PKG% > pid.txt 2>&1
set "PID="
set /p PID=<pid.txt

(
  echo ==== olliE install+test ^| %DATE% %TIME% ====
  echo ==== apk sha256: !WANTSHA! ====
  echo.
  echo ---- devices ----
  adb devices
  echo.
  echo ---- verdict ----
) > test-out.txt 2>&1

if "!PID!"=="" (
  echo [!] process NOT running after 25s - crashed or exited, see crash buffer below >> test-out.txt
) else (
  echo [+] process ALIVE after 25s, pid !PID! >> test-out.txt
)

(
  echo.
  echo ---- am start -W ----
  type launch-log.txt
  echo.
  echo ---- crash buffer ----
  adb logcat -d -b crash -v threadtime
  echo.
  echo ---- main buffer tail ----
  adb logcat -d -b main -v threadtime -t 1200
  echo.
  echo ---- modmenu lines ----
  adb logcat -d -b main -v threadtime -t 2000 ^| findstr /i "modmenu overlay hooks wire preload"
) >> test-out.txt 2>&1

echo(
echo ============================================
echo  DONE
echo  SEND THESE TWO FILES TO olliE:
echo    test-out.txt
echo    test-screen.png
echo  ^(both sit next to this script^)
echo ============================================
pause
