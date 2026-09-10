@echo off
echo ==========================================
echo Starting Cryptocurrency Project...
echo ==========================================

REM Check if Python 3.11 exists
py -3.11 --version >nul 2>&1

IF ERRORLEVEL 1 (
    echo.
    echo ERROR: Python 3.11 is not installed!
    echo Please install Python 3.11.
    pause
    exit /b
)

REM Create venv only if it doesn't exist
IF NOT EXIST "venv\Scripts\python.exe" (
    echo Creating Python 3.11 virtual environment...
    py -3.11 -m venv venv

    echo Installing dependencies...
    call venv\Scripts\activate.bat
    python -m pip install --upgrade pip
    pip install -r requirements.txt
) ELSE (
    echo Virtual environment found.
    call venv\Scripts\activate.bat
    echo Checking dependencies...
    python -m pip install -r requirements.txt
)

echo.
echo ==========================================
echo Starting application...
echo ==========================================
echo.

python main.py

pause