@echo off
rem FreeMilk for Windows - double-click this.
rem Runs FreeMilk.ps1 next to it, which finds the live session and opens it
rem in its own Edge/Chrome window (or starts a session first if none is up).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0FreeMilk.ps1" %*
if errorlevel 1 pause
