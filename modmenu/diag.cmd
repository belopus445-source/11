@echo off
rem olliE diag - grabs the crash log from the headset. plug the quest in,
rem run this, launch Gilla when asked, then send back gilla-crash-log.txt
echo === olliE diag ===
adb wait-for-device
adb logcat -c
echo.
echo Now put on the headset and launch Gilla. Wait until it crashes or loads.
echo Then come back here and press a key...
pause >nul
adb logcat -d -v time > gilla-crash-log.txt
echo --- app state --- >> gilla-crash-log.txt
adb shell dumpsys package com.playgilla.gilla | findstr /i "versionCode flags signatures" >> gilla-crash-log.txt
adb shell pidof com.playgilla.gilla >> gilla-crash-log.txt
echo.
echo Saved gilla-crash-log.txt next to this file.
echo Send me that file (or paste its last 50 lines) and I am on it.
pause
