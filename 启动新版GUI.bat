@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
set "PYTHONUTF8=1"
if not exist "venv\Scripts\pythonw.exe" goto :missing
"venv\Scripts\python.exe" -c "import webview, httpx" >nul 2>&1
if errorlevel 1 goto :missing
start "" "%~dp0venv\Scripts\pythonw.exe" -m mm_qbank.web_app
exit /b 0
:missing
echo Set up the project venv, then run: venv\Scripts\python.exe -m pip install -e ".[web]"
pause
exit /b 1
