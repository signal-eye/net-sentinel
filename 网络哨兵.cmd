@echo off
setlocal EnableExtensions
chcp 65001 >nul
title 网络哨兵 NetSentinel

rem 无黑窗口常驻启动网络哨兵。
rem 会真实校验 Python 3 可执行性（避开 Win10/11 Microsoft Store 的 WindowsApps\python.exe 假占位符），
rem 并在忘记勾选 PATH 时自动扫描默认安装目录。

set "SCRIPT=%~dp0net_sentinel.py"

rem 1) 优先通过官方 Python Launcher (py.exe) 验证 Python 3 是否可用，再用 pyw 无窗口启动
py -3 -c "import sys; sys.exit(0 if sys.version_info[0]>=3 else 1)" >nul 2>&1
if not errorlevel 1 (
    where pyw >nul 2>&1
    if not errorlevel 1 (
        start "" pyw -3 "%SCRIPT%"
        exit /b 0
    )
    start "" py -3 "%SCRIPT%"
    exit /b 0
)

rem 2) 验证 PATH 中的 python 是否为真实可用的 Python 3（过滤微软商店占位符）
python -c "import sys; sys.exit(0 if sys.version_info[0]>=3 else 1)" >nul 2>&1
if not errorlevel 1 (
    for /f "delims=" %%I in ('python -c "import os,sys; p=os.path.join(os.path.dirname(sys.executable),'pythonw.exe'); print(p if os.path.exists(p) else '')"') do set "PYW_PATH=%%I"
    if defined PYW_PATH (
        start "" "%PYW_PATH%" "%SCRIPT%"
        exit /b 0
    )
    start "" python "%SCRIPT%"
    exit /b 0
)

rem 3) 兜底扫描常见默认安装路径（兼容安装时未勾选 "Add python.exe to PATH" 的情况）
set "FOUND_PYW="
for /d %%D in ("%LocalAppData%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do (
    if exist "%%~fD\pythonw.exe" set "FOUND_PYW=%%~fD\pythonw.exe"
)
if defined FOUND_PYW (
    start "" "%FOUND_PYW%" "%SCRIPT%"
    exit /b 0
)

echo [网络哨兵] 未检测到可用的 Python 3 环境。
echo 请前往 https://www.python.org/downloads/ 下载安装 Python 3（建议勾选 "Add python.exe to PATH"）。
echo.
pause
exit /b 1
