@echo off
REM autoFlask launcher (ASCII only, no Cyrillic)
echo ============================================
echo  autoFlask - launch / build
echo ============================================
echo.

REM Step 1: find Python via py launcher (works without PATH)
py --version >nul 2>&1
if not errorlevel 1 (
    echo [OK] Found launcher: py
    set PY_CMD=py
    goto :found
)

REM Step 2: try python directly
python --version >nul 2>&1
if not errorlevel 1 (
    echo [OK] Found: python
    set PY_CMD=python
    goto :found
)

REM Step 3: portable python in pythonPortable\
if exist "%~dp0pythonPortable\python.exe" (
    echo [OK] Found portable: pythonPortable\python.exe
    set PY_CMD=%~dp0pythonPortable\python.exe
    goto :found
)

REM Step 4: not found - instructions
echo.
echo [ERROR] Python not found (neither py, nor python, nor portable).
echo.
echo Option 1 (recommended): installer from python.org
echo   1. Open https://www.python.org/downloads/
echo   2. Download Python 3.12 (Windows installer 64-bit)
echo   3. During install CHECK "Add python.exe to PATH"
echo   4. Re-run this bat after install
echo.
echo Option 2 (portable, no installer):
echo   1. Download python-3.12.x-embed-amd64.zip from python.org
echo   2. Extract to pythonPortable\ folder next to this bat
echo   3. Re-run this bat
echo.
pause
exit /b 1

:found
echo.
echo [1/2] Installing dependencies...
%PY_CMD% -m pip install --quiet mss opencv-python numpy pyautogui pyinstaller
if errorlevel 1 (
    echo [ERROR] pip install failed. Check internet.
    pause
    exit /b 1
)

echo.
echo [2/2] Launching GUI...
%PY_CMD% main.py
if errorlevel 1 (
    echo [ERROR] GUI failed. See above.
    pause
    exit /b 1
)