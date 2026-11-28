@echo off
REM Starts Loose Cut: finds moments, edits clips, and opens the dashboard in your browser.
REM Keep this window open while you work. Close it to stop everything.
cd /d "%~dp0.."
set "PATH=%LOCALAPPDATA%\Microsoft\WinGet\Links;%PATH%"
title Loose Cut - keep this window open while you work
python -m studio app
if errorlevel 1 (
  echo.
  echo Loose Cut stopped with an error. Send the text above to Claude.
)
pause
