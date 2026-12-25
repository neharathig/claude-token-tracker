@echo off
rem Double-click to set up this Windows laptop.
cd /d "%~dp0"
where py >nul 2>nul && (py -3 install_limits.py) || (python install_limits.py)
if errorlevel 1 echo Setup failed. Check that Python is installed, then send a photo of this window.
pause
