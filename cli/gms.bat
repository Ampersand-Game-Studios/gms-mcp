@echo off
REM Project-local wrapper for GMS Tools
REM Usage from repo root: .\cli\gms.bat --help
setlocal
set "REPO_ROOT=%~dp0.."
if defined PYTHONPATH (
    set "PYTHONPATH=%REPO_ROOT%\src;%PYTHONPATH%"
) else (
    set "PYTHONPATH=%REPO_ROOT%\src"
)
python -P -m gms_helpers.gms %*









