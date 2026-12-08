@echo off
setlocal
cd /d "%~dp0PROGRAM"
if not exist ".venv\Scripts\python.exe" (
  where py >nul 2>nul
  if errorlevel 1 (
    python -m venv .venv
  ) else (
    py -3 -m venv .venv
  )
  if errorlevel 1 goto fail
)
".venv\Scripts\python.exe" -m pip install -r requirements.txt -r requirements-camera.txt -r assistant\requirements-voice.txt
if errorlevel 1 goto fail
echo Ready. Run START.cmd from the main folder.
echo The assistant uses your Codex login. Run PROGRAM\INSTALL_VOICE.cmd if voice models are missing.
pause
exit /b 0
:fail
echo Install Python 3.11 or newer with Tk, then retry.
pause
exit /b 1
