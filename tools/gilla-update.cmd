@echo off
setlocal
rem gilla-update.cmd - rebuild + re-sign your local gilla-mod.apk with the
rem merged libmain.so + classes2.dex (deletes the old libmodmenu.so entry)
rem usage: gilla-update.cmd path\to\gilla-mod.apk [path\to\payload-dir]
rem output: <apk>-updated.apk next to the input apk
set "HERE=%~dp0"
if "%~1"=="" goto usage
if not exist "%~1" (echo base apk not found: %~1 & exit /b 1)
if "%~2"=="" (set "PAY=%HERE%updates") else (set "PAY=%~2")
if not exist "%PAY%\libmain.so" (echo payload not found: %PAY%\libmain.so & exit /b 1)
if not exist "%PAY%\classes2.dex" (echo payload not found: %PAY%\classes2.dex & exit /b 1)
"%HERE%gilla-update.exe" "%~1" "%PAY%" "%~dpn1-updated.apk"
if errorlevel 1 (echo UPDATE FAILED & exit /b 1)
echo.
echo updated: %~dpn1-updated.apk
echo install:  adb install -r "%~dpn1-updated.apk"
exit /b 0
:usage
echo usage: gilla-update.cmd path\to\gilla-mod.apk [path\to\payload-dir]
echo   default payload dir: updates next to this script (libmain.so + classes2.dex)
exit /b 1
