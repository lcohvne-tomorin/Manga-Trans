@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
cd /d "%~dp0"
title Manga-Trans 安装
echo ==========================================
echo    Manga-Trans 首次安装
echo ==========================================
echo.

set "PYEXE="
python --version >nul 2>nul && set "PYEXE=python"
if not defined PYEXE py -3 --version >nul 2>nul && set "PYEXE=py -3"
if not defined PYEXE goto nopython

if exist ".venv\Scripts\python.exe" goto envok
echo [1/3] 创建虚拟环境...
%PYEXE% -m venv .venv --system-site-packages
if errorlevel 1 goto venvfail
goto deps
:envok
echo [1/3] 虚拟环境已存在，跳过

:deps
echo [2/3] 安装依赖，首次可能需要几分钟...
".venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto depfail

echo.
if exist "data\models\manga-ocr-base\config.json" goto skipmodel
echo [3/3] 下载 OCR 模型（约 420MB，只需一次）...
".venv\Scripts\python.exe" -c "from manga_trans.ocr import get_engine; get_engine('ja'); print('日文 OCR 模型就绪')"
if errorlevel 1 echo [警告] 模型下载失败，可以以后再跑一次 setup.bat，不影响安装
goto aftermodel
:skipmodel
echo [3/3] 检测到随包模型 data\models，跳过下载
:aftermodel

echo.
echo ==========================================
echo   安装完成，以后双击 start.bat 启动
echo ==========================================
pause
exit /b 0

:nopython
echo [错误] 没找到 Python。
echo         请安装 Python 3.11 ~ 3.13，安装时务必勾选 Add python.exe to PATH
pause
exit /b 1

:venvfail
echo [错误] 虚拟环境创建失败
pause
exit /b 1

:depfail
echo.
echo [错误] 依赖安装失败，请把上面的报错发给我
pause
exit /b 1
