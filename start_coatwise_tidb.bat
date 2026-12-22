@echo off
rem Runs CoatWise locally against TiDB Cloud: settings come from .env.tidb
rem (never committed). start_coatwise.bat keeps using .env (local MySQL).
cd /d "%~dp0"
set COATWISE_ENV_FILE=.env.tidb
python app.py
