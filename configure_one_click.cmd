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

"%APP%" setup
if errorlevel 1 (
    echo 配置失败。
    pause
    exit /b 1
)

echo 配置完成。请继续双击 install_one_click.cmd 完成登录验证和开机安装。
pause
exit /b 0
