@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动广州 IMAX 选厅助手...
python app.py
if errorlevel 1 (
  echo.
  echo 启动异常，请检查上方错误信息。
  pause
)
