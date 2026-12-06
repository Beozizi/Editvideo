@echo off
rem PianoFlow portable launcher: uses the Python and ffmpeg bundled in this folder.
chcp 65001 >nul
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONUTF8=1"
"%~dp0python\python.exe" -s -m pianoflow %*
