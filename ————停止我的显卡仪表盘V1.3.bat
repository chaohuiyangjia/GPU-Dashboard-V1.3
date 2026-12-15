@echo off
chcp 65001 >nul
title BLLH 显卡仪表盘 V1.3
cd /d "%~dp0"
cls

echo.
echo.
echo.

rem ---- 运行横幅 PowerShell 脚本 ----
PowerShell -NoProfile -ExecutionPolicy Bypass -Command "chcp 65001 >$null; & '%~dp0\banner.ps1'"
echo.
echo.
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Console]::OutputEncoding=[Text.Encoding]::UTF8;$k=0; Get-NetTCPConnection -LocalPort 8091 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { try { Stop-Process -Id $_ -Force -ErrorAction Stop; Write-Output ('  [1] 已结束占用 8091 端口的进程 (PID ' + $_ + ')'); $k=1 } catch {} }; Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*llm_monitor.py*' } | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop; Write-Output ('  [2] 已结束仪表盘进程 (PID ' + $_.ProcessId + ')'); $k=1 } catch {} }; Start-Sleep -Seconds 1; if (Get-NetTCPConnection -LocalPort 8091 -State Listen -ErrorAction SilentlyContinue) { Write-Output '  [警告] 端口 8091 仍被占用, 请手动检查: netstat -ano | findstr 8091' } elseif ($k) { Write-Output '  [成功] 端口 8091 已释放, 仪表盘已停止. 模型服务不受影响.' } else { Write-Output '  [信息] 未找到正在运行的仪表盘, 端口 8091 空闲.' }"
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -like '*GPU*V1.3*.exe' } | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop; Write-Output ('  [3] 已结束 EXE 进程 (PID ' + $_.ProcessId + ')') } catch {} }"
echo.
pause
