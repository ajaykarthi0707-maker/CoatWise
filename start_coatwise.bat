@echo off
rem Runs the CoatWise web server and restarts it if it ever stops.
rem Double-click to start; keep the window open while you use the site.
rem Output goes to logs\server.log.
cd /d "%~dp0"
if not exist logs mkdir logs
:run
netstat -ano | findstr /R /C:":5000 .*LISTENING" >nul
if not errorlevel 1 (
    rem Another copy is already serving port 5000: check again shortly.
    timeout /t 30 /nobreak >nul
    goto run
)
echo [%date% %time%] Starting CoatWise >> logs\server.log
python app.py >> logs\server.log 2>&1
echo [%date% %time%] CoatWise stopped (exit code %errorlevel%), restarting in 5 seconds >> logs\server.log
timeout /t 5 /nobreak >nul
goto run
