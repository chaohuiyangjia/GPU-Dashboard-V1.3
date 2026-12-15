@echo off
chcp 65001 >nul
title 切换到 GPU 仪表盘 V1.3（关闭 V1.2）
cd /d "%~dp0"
cls

echo.
echo   ============================================================
echo    正在关闭旧版 V1.2 面板（8090），并启动 V1.3（8091）
echo.
echo    · V1.2 的数字是前端重复累加出来的（单日几百亿 token），是错的
echo    · V1.3 只认 llama-server 计数器，GPU0 / GPU1 分开统计
echo   ============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -Command "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $k=0; Get-NetTCPConnection -LocalPort 8090 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { try { Stop-Process -Id $_ -Force -ErrorAction Stop; Write-Output ('  [1] 已关闭占用 8090 的旧面板 (PID ' + $_ + ')'); $k=1 } catch {} }; Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*llm_monitor.py*' } | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop; Write-Output ('  [2] 已关闭 V1.2 源码进程 (PID ' + $_.ProcessId + ')'); $k=1 } catch {} }; Get-CimInstance Win32_Process | Where-Object { $_.Name -like '*V1.2*.exe' } | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop; Write-Output ('  [3] 已关闭 V1.2 EXE (PID ' + $_.ProcessId + ')'); $k=1 } catch {} }; if (-not $k) { Write-Output '  [信息] 8090 上没有正在运行的 V1.2' }"

timeout /t 1 >nul

if exist "%~dp0GPU显卡仪表盘V1.3.exe" (
    echo.
    echo   正在启动 V1.3 ...
    start "" "%~dp0GPU显卡仪表盘V1.3.exe"
    exit /b 0
)
if exist "%~dp0dist\GPU显卡仪表盘V1.3.exe" (
    echo.
    echo   正在启动 V1.3 ...
    start "" "%~dp0dist\GPU显卡仪表盘V1.3.exe"
    exit /b 0
)

echo.
echo   [提示] 没找到 EXE，改用源码方式启动 V1.3 ...
python main_v13.py