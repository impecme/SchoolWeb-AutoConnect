@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "APP=%~dp0SchoolWebAutoConnect.exe"
if not exist "%APP%" (
    echo 未找到 SchoolWebAutoConnect.exe，请确认此文件与脚本位于同一目录。
    pause
    exit /b 1
)
if not exist "%~dp0_internal\python313.dll" (
    echo 缺少运行库，请先完整解压 ZIP，再从解压目录运行此脚本。
    pause
    exit /b 1
)

"%APP%" setup
if errorlevel 1 (
    echo 配置失败。
    pause
    exit /b 1
)

echo 配置完成。请双击 install_one_click.cmd，让后台监控载入新设置。
pause
exit /b 0
