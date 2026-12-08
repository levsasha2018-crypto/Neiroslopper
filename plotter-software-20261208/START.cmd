@echo off
setlocal
cd /d "%~dp0"
set "PLOTTER_PYTHON=%~dp0PROGRAM\.venv\Scripts\pythonw.exe"
if not exist "%PLOTTER_PYTHON%" set "PLOTTER_PYTHON=%~dp0..\..\plotter_v1\.venv\Scripts\pythonw.exe"
if not exist "%PLOTTER_PYTHON%" (
  echo Run INSTALL_FULL.cmd first.
  pause
  exit /b 1
)
start "" "%PLOTTER_PYTHON%" "%~dp0launch.py"
