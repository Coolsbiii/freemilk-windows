@echo off
rem FreeMilk for Windows - double-click this.
rem Runs FreeMilk.ps1 next to it, which finds the live session and opens it
rem in its own Edge/Chrome window (or starts a session first if none is up).
rem FreeMilk.bat -Setup saves a GitHub token (DPAPI-encrypted) so starting a
rem session needs no browser trip to the Actions page.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0FreeMilk.ps1" %*
if errorlevel 1 pause
