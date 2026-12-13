@echo off
rem ==== mm-qbank GUI quick launcher (nursing question bank) ====
setlocal
cd /d "%~dp0"

set "PYW=%~dp0venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=%~dp0venv\Scripts\python.exe"

if exist "%PYW%" goto :launch_source

if exist "%~dp0dist\mm-qbank-gui\mm-qbank-gui.exe" (
    start "" "%~dp0dist\mm-qbank-gui\mm-qbank-gui.exe"
    exit /b 0
)

echo [错误] 找不到可用的程序入口：
echo    1^) venv\Scripts\pythonw.exe   —— 请先运行 init-venv.ps1 初始化环境
echo    2^) dist\mm-qbank-gui\mm-qbank-gui.exe
echo.
pause
exit /b 1

:launch_source
start "" "%PYW%" -m mm_qbank.gui_app
exit /b 0
