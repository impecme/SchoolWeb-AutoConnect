@echo off
setlocal EnableExtensions
chcp 65001 >nul
set "APP=%~dp0SchoolWebAutoConnect.exe"
if not exist "%APP%" set "APP=%~dp0release\SchoolWebAutoConnect.exe"
if not exist "%APP%" (
    echo 未找到程序，请先完整解压 ZIP。
    pause
    exit /b 1
)
"%APP%" disable
set "RESULT=%ERRORLEVEL%"
if "%RESULT%"=="0" echo 需要恢复时双击 install_one_click.cmd。
pause
exit /b %RESULT%
