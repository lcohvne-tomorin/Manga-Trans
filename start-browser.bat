@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
cd /d "%~dp0"
title Manga-Trans - 浏览器模式
if not exist ".venv\Scripts\python.exe" goto noenv
rem 不用内置窗口，起服务后调用系统默认浏览器
".venv\Scripts\python.exe" desktop.py --browser
if errorlevel 1 goto failed
goto end

:noenv
echo.
echo   还没有安装运行环境，请先双击 setup.bat
echo.
pause
goto end

:failed
echo.
echo   启动失败，请看上面的报错
echo.
pause

:end
