@echo off
rem Stops the HRMS attendance agent and removes it from startup.
rem Right-click this file and choose "Run as administrator".
setlocal

set TASK=HRMS Attendance Agent

net session >nul 2>&1
if errorlevel 1 (
  echo.
  echo This has to run as administrator.
  echo Right-click uninstall.bat and choose "Run as administrator".
  echo.
  pause
  exit /b 1
)

schtasks /query /tn "%TASK%" >nul 2>&1
if errorlevel 1 (
  echo The agent is not installed.
  pause
  exit /b 0
)

schtasks /end /tn "%TASK%" >nul 2>&1
schtasks /delete /tn "%TASK%" /f >nul

echo.
echo Stopped and removed from startup. The files and the log are left alone.
echo.
pause
exit /b 0
