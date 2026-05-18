@echo off
REM Runs SayLect in a visible console so you can read any errors.
cd /d "%~dp0"
".venv\Scripts\python.exe" saylect.py
echo.
echo SayLect has exited. See saylect.log for details.
pause
