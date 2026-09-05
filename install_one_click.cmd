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

if not exist "%CONFIG%" (
    echo 首次运行，请填写校园网信息。
    "%APP%" setup
    if errorlevel 1 (
        echo 配置失败。
        pause
        exit /b 1
    )
)

echo 正在验证校园网登录...
"%APP%" login
if errorlevel 1 (
    echo 首次登录验证失败，请重新填写配置后再验证一次。
    "%APP%" setup
    if errorlevel 1 (
        echo 重新配置失败。
        pause
        exit /b 1
    )
    echo 正在重新验证校园网登录...
    "%APP%" login
    if errorlevel 1 (
        echo 登录验证仍未通过，请检查校园网连接、账号和密码。
        pause
        exit /b 1
    )
)

echo 正在安装开机自动连接...
"%APP%" install
if errorlevel 1 (
    echo 开机自动连接安装失败。
    pause
    exit /b 1
)

echo.
echo 安装完成。以后登录 Windows 后会自动连接校园网。
pause
exit /b 0
