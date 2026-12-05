@echo off
title Empaquetador J.A.R.V.I.S. (.EXE integrado en Monitor)
cd /d "%~dp0"
pip install pyinstaller
pyinstaller --noconfirm --onedir --windowed --name "JARVIS_OS" --add-data "static;static" --add-data "hologram_popup.py;." --add-data "agent_cursor.py;." --add-data "chrome_and_gui_agent.py;." --add-data "jarvis_memory.py;." --add-data "jarvis_system_suite.py;." --add-data "screen_vision.py;." --add-data "live_seaglass_bridge.py;." --add-data "AGENTS.md;." jarvis_daemon.py
echo.
echo Listo! Tu ejecutable integrado esta en: dist\JARVIS_OS\JARVIS_OS.exe
pause
