@echo off
setlocal
pushd "%~dp0"
start "" "%~dp0.venv\Scripts\pythonw.exe" -B -m qmt_bridge.panel %*
popd
