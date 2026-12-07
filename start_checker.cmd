@echo off
setlocal
cd /d "%~dp0"
python desktop_app.py
if errorlevel 1 goto failed
exit /b 0
:failed
echo Checker stopped. See the message above.
pause
exit /b 1
