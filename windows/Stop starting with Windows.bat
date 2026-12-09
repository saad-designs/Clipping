@echo off
REM Undoes "Start with Windows.bat": Loose Cut no longer starts by itself.
powershell -NoProfile -Command "Remove-Item -ErrorAction SilentlyContinue ([Environment]::GetFolderPath('Startup')+'\Loose Cut.lnk')"
echo Done. Loose Cut won't start by itself any more.
pause
