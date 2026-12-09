@echo off
REM Makes Loose Cut start by itself every time you sign in to Windows (for the laptop that runs it all the time).
REM To undo: double-click "Stop starting with Windows.bat".
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\Loose Cut.lnk'); $s.TargetPath='%~dp0Start Loose Cut.bat'; $s.WorkingDirectory='%~dp0..'; $s.WindowStyle=7; $s.Save()"
if errorlevel 1 (
  echo Something went wrong. Send the text above to Claude.
) else (
  echo Done. Loose Cut will start by itself when you sign in to Windows.
)
pause
