@echo off
rem olliE diag v2 - ONE-SHOT capture. plug the quest in, run this file,
rem launch Gilla when asked, then send back the single gilla-crash-log.txt
rem that appears next to this script. nothing else needed.
setlocal
echo === olliE diag v2 ===
adb wait-for-device
echo [1/4] device + package state...

> gilla-crash-log.txt (
  echo ==== BUILD PROPS ====
)
adb shell getprop ro.build.version.release >> gilla-crash-log.txt
adb shell getprop ro.vros.build.version >> gilla-crash-log.txt
adb shell getprop ro.product.model >> gilla-crash-log.txt

>> gilla-crash-log.txt (
  echo.
  echo ==== PACKAGE STATE ====
)
adb shell dumpsys package com.playgilla.gilla | findstr /i "versionName versionCode codePath lastUpdateTime firstInstall installer flags primaryCpuAbi" >> gilla-crash-log.txt

>> gilla-crash-log.txt (
  echo.
  echo ==== INSTALLED APK IDENTITY ^(compare sha256 with the download^) ====
  echo expected: be294e8413f5ffd720eb9a9a2b17dcf08822393d849cbbbabbb179943d5c6dc6 698698449 bytes
)
adb shell "pm path com.playgilla.gilla" >> gilla-crash-log.txt
adb shell "sha256sum $(pm path com.playgilla.gilla | sed 's/package://')" >> gilla-crash-log.txt
adb shell "stat -c '%%s bytes' $(pm path com.playgilla.gilla | sed 's/package://')" >> gilla-crash-log.txt

echo [2/4] clearing old logs...
adb logcat -b all -c

echo.
echo [3/4] NOW: put on the headset, launch Gilla from the library.
echo       Let it crash or load fully. Then come back and press a key...
pause >nul

echo [4/4] capturing...
>> gilla-crash-log.txt (
  echo.
  echo ==== CRASH BUFFER ====
)
adb logcat -d -b crash -v threadtime >> gilla-crash-log.txt
>> gilla-crash-log.txt (
  echo.
  echo ==== MAIN+SYSTEM+EVENTS ^(full window since clear^) ====
)
adb logcat -d -b main,system,events -v threadtime >> gilla-crash-log.txt
>> gilla-crash-log.txt (
  echo.
  echo ==== ACTIVITY STATE AT CAPTURE ====
)
adb shell "dumpsys activity activities | grep -iE 'gilla|ResumedActivity|topResumed'" >> gilla-crash-log.txt
adb shell pidof com.playgilla.gilla >> gilla-crash-log.txt

echo.
echo Saved gilla-crash-log.txt next to this file. Send me that ONE file.
echo Also tell me in chat: what did you SEE in the headset (black screen?
echo crash dialog? the desk with two buttons? unity logo?) and when it died.
pause
