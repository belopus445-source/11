@echo off
chcp 6501 >nul
REM ============================================================
REM  MaskedLoveAI.exe build (Windows)
REM  Usage:  build_exe.bat
REM  Result: dist\MaskedLoveAI.exe  (one file, console)
REM ============================================================
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found. Install Python 3.11+ from python.org
  echo         and tick "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist ".venv-build" (
  echo [1/4] Creating build virtualenv...
  python -m venv .venv-build
)
call .venv-build\Scripts\activate.bat

echo [2/4] Installing dependencies...
python -m pip install --upgrade pip
python -m pip install "playwright>=1.44" pyinstaller
if errorlevel 1 goto :fail

echo [3/4] Running tests...
python -m unittest discover -s tests -v
if errorlevel 1 goto :fail

echo [4/4] Building MaskedLoveAI.exe...
pyinstaller --clean --noconfirm MaskedLoveAI.spec
if errorlevel 1 goto :fail

echo.
echo ============================================================
echo  DONE: dist\MaskedLoveAI.exe
echo.
echo  First run on a PC:
echo    1) copy dist\MaskedLoveAI.exe to any folder
echo    2) run:  MaskedLoveAI.exe setup
echo    3) run:  MaskedLoveAI.exe check-ai
echo    4) run:  MaskedLoveAI.exe install-browser
echo    5) run:  MaskedLoveAI.exe run
echo  Or just double-click the exe - a menu will open.
echo ============================================================
pause
exit /b 0

:fail
echo.
echo [ERROR] Build failed - see the log above.
pause
exit /b 1
