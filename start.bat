@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"

if not defined RANKWATCH_PORT set "RANKWATCH_PORT=8501"
set "HEADLESS=false"
if /i "%~1"=="--no-browser" set "HEADLESS=true"

if not exist ".venv\Scripts\python.exe" (
    echo [Shower Rank] Creating virtual environment...
    py -3 -m venv .venv >nul 2>nul
    if not exist ".venv\Scripts\python.exe" python -m venv .venv >nul 2>nul
    if not exist ".venv\Scripts\python.exe" (
        echo.
        echo [Shower Rank] Python 3.11+ was not found.
        echo Please install Python from https://www.python.org/downloads/ and check "Add python.exe to PATH", then run start.bat again.
        goto :fail
    )
)

".venv\Scripts\python.exe" -c "import streamlit, pandas, lxml, httpx, yaml, pydantic, openpyxl" >nul 2>nul
if errorlevel 1 (
    echo [Shower Rank] Installing dependencies from requirements.txt...
    if defined RANKWATCH_PIP_INDEX (
        echo [Shower Rank] Using custom package index...
        ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -i "%RANKWATCH_PIP_INDEX%" -r requirements.txt
    ) else (
        echo [Shower Rank] Trying Tsinghua PyPI mirror first...
        ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --timeout 60 --retries 2 -i "https://pypi.tuna.tsinghua.edu.cn/simple" --trusted-host pypi.tuna.tsinghua.edu.cn -r requirements.txt
        if errorlevel 1 (
            echo [Shower Rank] Mirror failed, retrying official PyPI...
            ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
        )
    )
    if errorlevel 1 goto :fail
)

echo [Shower Rank] Serving at http://127.0.0.1:%RANKWATCH_PORT%
echo [Shower Rank] Press Ctrl+C in this window to stop.
".venv\Scripts\python.exe" -m streamlit run "src\rankwatch\app.py" --server.address 127.0.0.1 --server.port %RANKWATCH_PORT% --server.headless %HEADLESS% --browser.gatherUsageStats false
if errorlevel 1 goto :fail
exit /b 0

:fail
echo.
echo [Shower Rank] Startup failed. Check the messages above.
pause
exit /b 1
