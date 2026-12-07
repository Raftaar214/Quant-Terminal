@echo off
rem Backup way to start the option alarm when OptionAlarm.exe is blocked. Needs Python 3.10+ (see REQUIREMENTS.txt).
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 option_alarm.py %*
) else (
    python option_alarm.py %*
)
if errorlevel 1 (
    echo.
    echo The alarm could not start. Is Python 3.10 or newer installed with "Add python.exe to PATH"?
    pause
)
