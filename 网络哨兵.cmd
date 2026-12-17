@echo off
chcp 65001 >nul
title 网络哨兵
rem 无黑窗口常驻启动网络哨兵。自动查找 Python，脚本路径相对定位，可放任意目录。
rem 主程序自带单实例保护，重复双击不会开出多个。

set "SCRIPT=%~dp0net_sentinel.py"

rem 1) 优先用 pyw（Windows Python Launcher 的无窗口入口）
where pyw >nul 2>&1
if %errorlevel%==0 (
    start "" pyw "%SCRIPT%"
    exit /b 0
)

rem 2) 其次用 pythonw（PATH 中的无窗口解释器）
where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw "%SCRIPT%"
    exit /b 0
)

rem 3) 兜底用 python（会短暂显示窗口，但至少能跑）
where python >nul 2>&1
if %errorlevel%==0 (
    start "" python "%SCRIPT%"
    exit /b 0
)

echo [网络哨兵] 没找到 Python，请先安装 Python 3 并勾选 "Add Python to PATH"。
pause
exit /b 1
