@echo off
rem FreeMilk PC link - double-click this.
rem Runs FreeMilkPC.ps1 next to it: a small MCP server on this PC behind a
rem Cloudflare tunnel. It prints a URL to paste into FreeMilk's Integrations
rem (Add MCP Server...). Keep the window open while you want the link live.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0FreeMilkPC.ps1" %*
if errorlevel 1 pause
