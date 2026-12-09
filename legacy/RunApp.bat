@echo off
echo Starting PotteryApp...
set "PYTHONPATH=%~dp0..\core;%PYTHONPATH%"
cd /d "%~dp0"
py -3.11 "%~dp0main.py"
pause
