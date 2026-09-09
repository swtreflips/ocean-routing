@echo off
:: Change to the directory where this .bat file is located
cd /d "%~dp0"

:: Prefer the repo-local venv (per-machine, gitignored). Falls back to the shared
:: Anaconda env on the original workstation, whose paths don't exist elsewhere.
set "VENV=%~dp0..\..\..\.venv\Scripts\python.exe"
if exist "%VENV%" (
    "%VENV%" main.py
) else (
    call C:\Users\LuisMiguelHernandezT\anaconda3\Scripts\activate.bat schedules
    python main.py
)
