@echo off
rem Installs the HRMS attendance agent and makes it start at every boot.
rem Right-click this file and choose "Run as administrator".
setlocal
cd /d "%~dp0"

set TASK=HRMS Attendance Agent

net session >nul 2>&1
if errorlevel 1 (
  echo.
  echo This has to run as administrator.
  echo Right-click install.bat and choose "Run as administrator".
  echo.
  pause
  exit /b 1
)

where python >nul 2>&1
if errorlevel 1 (
  echo.
  echo Python was not found.
  echo Install Python 3.9 or newer from python.org and tick "Add python.exe to PATH",
  echo then run this again.
  echo.
  pause
  exit /b 1
)

if not exist "venv\Scripts\python.exe" (
  echo Creating the virtual environment...
  python -m venv venv || goto :fail
)

echo Installing dependencies...
venv\Scripts\python.exe -m pip install --quiet --upgrade pip || goto :fail
venv\Scripts\python.exe -m pip install --quiet -r requirements.txt || goto :fail

if not exist agent.ini (
  copy /y agent.example.ini agent.ini >nul
  echo.
  echo agent.ini has been created. Paste the agent key from HRMS into it,
  echo save, close Notepad, then run install.bat again.
  echo.
  notepad agent.ini
)

findstr /r /c:"^ *agent_key *= *hrmsagt_" agent.ini >nul
if errorlevel 1 (
  echo.
  echo agent_key is not filled in yet in agent.ini.
  echo Mint it in HRMS, paste it in, then run this again.
  echo.
  pause
  exit /b 1
)

echo.
echo Checking the server and the terminal...
venv\Scripts\python.exe hrms_agent.py --test
if errorlevel 1 (
  echo.
  echo The check failed - see the message above. Nothing has been installed.
  echo.
  pause
  exit /b 1
)

schtasks /query /tn "%TASK%" >nul 2>&1
if not errorlevel 1 schtasks /delete /tn "%TASK%" /f >nul

schtasks /create /tn "%TASK%" /sc onstart /ru SYSTEM /rl highest /f /tr "\"%~dp0venv\Scripts\pythonw.exe\" \"%~dp0hrms_agent.py\" --config \"%~dp0agent.ini\"" || goto :fail

schtasks /run /tn "%TASK%" >nul

echo.
echo Done. The agent is running now and will start again on its own every
echo time this PC boots, whether or not anyone logs in.
echo.
echo Log file: %~dp0hrms-agent.log
echo To stop it: run uninstall.bat as administrator.
echo.
pause
exit /b 0

:fail
echo.
echo Install failed - see the message above.
echo.
pause
exit /b 1
