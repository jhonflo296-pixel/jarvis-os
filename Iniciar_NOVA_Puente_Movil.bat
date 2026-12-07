@echo off
cd /d "%~dp0"
start "" pythonw.exe "%~dp0main.py" --lan-bridge
exit
