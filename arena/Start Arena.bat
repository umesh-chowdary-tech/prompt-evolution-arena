@echo off
title Prompt Evolution Arena
cd /d "%~dp0"
echo Starting the Prompt Evolution Arena. Your browser will open; keep this window open while you use it.
python arena.py --ui
if errorlevel 1 pause
