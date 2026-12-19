@echo off
rem Opens the Render Video HM render app (for editors). Uses the bundled Python and ffmpeg.
cd /d "%~dp0"
set "PIANOFLOW_HOME=%~dp0."
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONUTF8=1"
start "" "%~dp0python\pythonw.exe" -s -m pianoflow.app.render_app
