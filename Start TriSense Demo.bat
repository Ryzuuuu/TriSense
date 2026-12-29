@echo off
title TriSense demo - keep this window open
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Python environment not found in .venv. See the Setup part of README.md.
  pause
  exit /b 1
)
powershell -NoProfile -Command "try { $r = Invoke-WebRequest http://127.0.0.1:5000/ -UseBasicParsing -TimeoutSec 3; if ($r.Content -match 'TriSense') { exit 0 } } catch { }; exit 1"
if not errorlevel 1 (
  echo The demo is already running. Opening the page.
  start "" http://127.0.0.1:5000/
  exit /b 0
)
echo Starting TriSense. The page opens by itself in a few seconds.
echo Keep this window open during the demo. Close it to stop.
start "" /b powershell -NoProfile -Command "for ($i = 0; $i -lt 90; $i++) { try { $null = Invoke-WebRequest http://127.0.0.1:5000/ -UseBasicParsing -TimeoutSec 2; Start-Process http://127.0.0.1:5000/; break } catch { Start-Sleep 1 } }"
".venv\Scripts\python.exe" emulator_server.py
echo.
echo The demo has stopped. Read the message above if you did not close it yourself.
pause
