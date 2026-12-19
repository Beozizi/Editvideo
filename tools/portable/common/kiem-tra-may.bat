@echo off
rem Checks whether this machine can run Render Video HM. Result goes to kiem-tra-may.txt.
chcp 65001 >nul
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONUTF8=1"
"%~dp0python\python.exe" -s "%~dp0kiem_tra_may.py"
echo.
pause
