@echo off
chcp 936 >nul
cd /d "%~dp0"

echo ============================================
echo   校园快递代取管理系统
echo ============================================
echo.

echo [1/2] 检查并安装依赖（首次运行需联网，约 10-30 秒）...
python -m pip install -r requirements.txt -q

echo [2/2] 启动系统...
echo 启动完成后请打开浏览器：http://127.0.0.1:5000
echo 关闭本窗口即停止服务。
echo.
python app.py

echo.
echo 系统已停止运行。
pause
