@echo off
chcp 936 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" goto noenv
rem 内置 WebView2 窗口，不打开浏览器。关掉窗口 = 退出程序。
rem 启动失败会弹提示框，详细日志在 data\desktop.log
start "" ".venv\Scripts\pythonw.exe" desktop.py
goto end

:noenv
echo.
echo   还没有安装运行环境，请先双击 setup.bat
echo.
pause

:end
