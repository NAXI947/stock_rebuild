@echo off
setlocal
pushd "%~dp0"
set "PY=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PY%" set "PY=%~dp0..\.venv\Scripts\pythonw.exe"
start "" "%PY%" -B -m qmt_bridge.sync_panel --config "%LOCALAPPDATA%\HermesQmtBridge\pos-sync\config.json"
popd
