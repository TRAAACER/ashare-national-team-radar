@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" goto missing
if not exist "app.py" goto missing
".venv\Scripts\python.exe" -X utf8 "app.py" --enable-schedule --schedule-time 22:30
set "rc=%errorlevel%"
goto finish
:missing
echo Missing .venv or app.py. See README.md.
set "rc=1"
:finish
popd
pause
exit /b %rc%
