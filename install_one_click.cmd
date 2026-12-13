@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "APP=%~dp0SchoolWebAutoConnect.exe"
set "CONFIG=%LOCALAPPDATA%\SchoolWebAutoConnect\config.json"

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

if not exist "%CONFIG%" (
    echo 首次运行，请填写校园网信息。
    "%APP%" setup
    if errorlevel 1 (
        echo 配置失败。
        pause
        exit /b 1
    )
)

rem install validates the saved credentials locally and starts the monitor.
rem Captive portals and temporary network errors are handled by watch.
echo 正在安装开机自动连接...
"%APP%" install
if errorlevel 1 (
    echo 开机自动连接安装失败。
    pause
    exit /b 1
)

echo.
echo 安装完成。监控已在后台运行，以后登录 Windows 时会自动启动。
pause
exit /b 0
