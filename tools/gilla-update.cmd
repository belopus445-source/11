@echo off
setlocal
rem gilla-update.cmd - rebuild + re-sign your local gilla-mod.apk with a new libmodmenu.so
rem usage: gilla-update.cmd path\to\gilla-mod.apk [path\to\libmodmenu.so]
rem output: <apk>-updated.apk next to the input apk
set "HERE=%~dp0"
if "%~1"=="" goto usage
if not exist "%~1" (echo base apk not found: %~1 & exit /b 1)
if "%~2"=="" (set "SO=%HERE%updates\libmodmenu.so") else (set "SO=%~2")
if not exist "%SO%" (echo so not found: %SO% & exit /b 1)
"%HERE%gilla-update.exe" "%~1" "%SO%" "%~dpn1-updated.apk"
if errorlevel 1 (echo UPDATE FAILED & exit /b 1)
echo.
echo updated: %~dpn1-updated.apk
echo install:  adb install -r "%~dpn1-updated.apk"
exit /b 0
:usage
echo usage: gilla-update.cmd path\to\gilla-mod.apk [path\to\libmodmenu.so]
echo   default so: updates\libmodmenu.so next to this script
exit /b 1
