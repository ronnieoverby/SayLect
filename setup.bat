@echo off
REM SayLect installer for Windows.
REM Creates a Python virtual environment in .venv and installs every dependency.

cd /d "%~dp0"

echo Creating Python virtual environment in .venv ...
python -m venv .venv
if errorlevel 1 (
    echo.
    echo Could not create the virtual environment.
    echo Ensure Python 3.11 or newer is installed and on PATH ^(try: python --version^).
    pause
    exit /b 1
)

echo Upgrading pip ...
.venv\Scripts\python.exe -m pip install --upgrade pip

echo Installing dependencies from requirements.txt ...
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo Dependency install failed.
    pause
    exit /b 1
)

echo Swapping onnxruntime for the DirectML build so SayLect can use the GPU ...
.venv\Scripts\python.exe -m pip uninstall -y onnxruntime
.venv\Scripts\python.exe -m pip install onnxruntime-directml

echo.
echo Setup complete. Double-click "Start SayLect.vbs" to launch.
echo The Supertonic model ^(a few hundred MB^) will download on the first run.
pause
