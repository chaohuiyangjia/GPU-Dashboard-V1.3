@echo off
chcp 65001 >nul
title BLLH GPU Panel V1.3
cd /d "%~dp0"
cls

echo.
echo.

rem ---- 0. 面板端口 (默认 8090, 可传参覆盖: 启动我的显卡仪表盘.bat 8100) ----
set "MONITOR_PORT=8091"
if not "%~1"=="" set "MONITOR_PORT=%~1"

rem ---- 运行横幅 PowerShell 脚本 (确保 UTF-8 编码正确) ----
PowerShell -NoProfile -ExecutionPolicy Bypass -Command "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; chcp 65001 >$null; & '%~dp0\banner.ps1'"
echo.

rem ---- 1. 优先跑打包好的 EXE (加密版, 不需要 Python) ----
if exist "%~dp0GPU显卡仪表盘V1.3.exe" (
    start "" "%~dp0GPU显卡仪表盘V1.3.exe" --open
    exit /b 0
)
if exist "%~dp0dist\GPU显卡仪表盘V1.3.exe" (
    start "" "%~dp0dist\GPU显卡仪表盘V1.3.exe" --open
    exit /b 0
)

rem ---- 2. 没有 EXE 就跑源码, 先找 Python ----
set "PY="
python -c "import sys" >nul 2>&1 && set "PY=python"
if not defined PY (
    py -3 -c "import sys" >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
    echo   [ERROR] Python not found. Please install Python 3.8+ and check "Add Python to PATH".
    echo.
    pause
    exit /b 1
)

rem ---- 2. Check monitor port in use ----
netstat -ano | findstr "127.0.0.1:%MONITOR_PORT%" | findstr LISTENING >nul
if not errorlevel 1 (
    echo   [INFO] Port %MONITOR_PORT% is already in use. The monitor may already be running.
    echo          Open http://127.0.0.1:%MONITOR_PORT% in your browser
    echo          If page not loading, double-click the V1.3 stop bat first.
    echo.
)

rem ---- 3. Auto-open browser after 2 seconds ----
start "" /b ping -n 3 127.0.0.1 >nul && start "" "http://127.0.0.1:%MONITOR_PORT%"

rem ---- 4. Run monitor (closing this window = stopping, will NOT kill models) ----
%PY% llm_monitor.py

echo.
echo   Monitor stopped. Port 8090 released.
pause
