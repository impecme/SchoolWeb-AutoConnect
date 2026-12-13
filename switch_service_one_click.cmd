@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "APP=%~dp0SchoolWebAutoConnect.exe"
if not exist "%APP%" goto incomplete
if not exist "%~dp0_internal\python313.dll" goto incomplete
if not exist "%~dp0runtime-manifest.json" goto incomplete
if not exist "%LOCALAPPDATA%\SchoolWebAutoConnect\config.json" (
    echo 请先双击 install_one_click.cmd 完成首次安装。
    pause
    exit /b 1
)

echo 切换线路将沿用本机保存的校园网账号和密码。
"%APP%" install --choose-service
if errorlevel 1 (
    echo 切换失败，请查看上方提示。
    pause
    exit /b 1
)
pause
exit /b 0

:incomplete
echo 缺少程序或运行文件，请完整解压 ZIP 后重试。
pause
exit /b 1
