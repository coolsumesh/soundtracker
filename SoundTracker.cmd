@echo off
rem Double-click to start the SoundTracker dashboard (or open it if it's already running).
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" webui.py --open --log usage.csv
