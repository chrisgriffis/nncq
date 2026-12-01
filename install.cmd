@echo off
rem nncq installer: double-click this, or from a terminal: install.cmd [-Lite ^| -Full] [-Yes] [-Agents copilot,claude,vs] ...
rem (all options: tools\install.ps1). Runs in Windows PowerShell; changes nothing outside this folder.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\install.ps1" %*
exit /b %ERRORLEVEL%
