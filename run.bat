@echo off
cd /d "%~dp0"
.venv\Scripts\python.exe screen_guide.py %*
pause
