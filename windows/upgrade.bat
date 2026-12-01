@echo off
rem The block is parsed in full before it runs, so upgrade.ps1 can safely replace this file.
(
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0upgrade.ps1"
  pause
  exit /b
)
