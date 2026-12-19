@echo off
rem Opens the Join Video HM app (joins finished videos into one file). Uses the bundled Python and ffmpeg.
cd /d "%~dp0"
set "PIANOFLOW_HOME=%~dp0."
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONUTF8=1"
start "" "%~dp0python\pythonw.exe" -s -m pianoflow.app.join_app
