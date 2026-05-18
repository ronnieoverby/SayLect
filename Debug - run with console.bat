@echo off
REM Runs Supertonic TTS in a visible console so you can read any errors.
cd /d "%~dp0"
".venv\Scripts\python.exe" supertonic_tts.py
echo.
echo Supertonic TTS has exited. See supertonic_tts.log for details.
pause
