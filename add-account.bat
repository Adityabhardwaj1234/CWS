@echo off
cd /d "%~dp0"
set /p NAME="Account name (e.g. work): "
if "%NAME%"=="" set NAME=default
python -m claudebridge accounts add --name "%NAME%"
pause
