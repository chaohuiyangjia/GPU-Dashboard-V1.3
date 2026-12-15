@echo off
chcp 65001 >nul
title 打包 GPU 显卡仪表盘 V1.3 (Nuitka 机器码编译)
cd /d "%~dp0"
cls
echo.
echo   ============================================================
echo    把 V1.3 编译成单文件 EXE（Nuitka C 后端，机器码，防反编译）
echo    - 包里不含 .py / .pyc，解包工具拿不到源码
echo    - 首次运行会下载 Zig 工具链（约 100 MB），之后走缓存
echo   ============================================================
echo.

rem Python 3.13 才走 Zig 后端（3.12 会去 GitHub 下 MinGW，国内常失败）
set "PY="
py -3.13 -c "import nuitka" >nul 2>&1 && set "PY=py -3.13"
if not defined PY (
    python -c "import sys,nuitka; assert sys.version_info[:2]==(3,13)" >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo   [ERROR] 没找到带 Nuitka 的 Python 3.13。
    echo           先执行: py -3.13 -m pip install nuitka zstandard ordered-set
    echo.
    pause
    exit /b 1
)

if not exist "dist" mkdir "dist"

rem SCons 的 intelc 工具会读这个变量，缺失会直接崩
if not defined PROCESSOR_ARCHITECTURE set "PROCESSOR_ARCHITECTURE=AMD64"

%PY% -m nuitka --onefile --windows-console-mode=force --assume-yes-for-downloads ^
  --python-flag=no_docstrings,no_asserts ^
  --include-data-files=index.html=index.html ^
  --include-data-files=banner.ps1=banner.ps1 ^
  --include-data-files=logo.ico=logo.ico ^
  --include-data-files=logo.png=logo.png ^
  --include-data-files=favicon.svg=favicon.svg ^
  --include-data-files=three.min.js=three.min.js ^
  --include-data-files=data\v12_history.json=v12_history.json ^
  --windows-icon-from-ico=logo.ico ^
  --company-name="BLLH - 本地 AI 工作台" ^
  --product-name="GPU 显卡仪表盘 V1.3" ^
  --file-version=1.3.0.0 --product-version=1.3.0.0 ^
  --file-description="GPU 显卡仪表盘 V1.3 (终端版)" ^
  --copyright="Local AI Workbench 2.0" ^
  --output-dir=build_nuitka --output-filename="GPU显卡仪表盘V1.3.exe" ^
  main_v13.py

if errorlevel 1 (
    echo.
    echo   [FAILED] 打包失败，看上面的报错。
    pause
    exit /b 1
)

copy /y "build_nuitka\GPU显卡仪表盘V1.3.exe" "dist\GPU显卡仪表盘V1.3.exe" >nul
echo.
echo   [OK] 产物: dist\GPU显卡仪表盘V1.3.exe
echo        双击即启动（终端窗口 = 程序本身），数据写在 EXE 同级 stats_v13.json
echo.
pause