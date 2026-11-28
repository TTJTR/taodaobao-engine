@echo off
powershell.exe -NoProfile -File "%~dp0start_local_dev.ps1" %*
exit /b %ERRORLEVEL%
