@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set "PY_CMD="
where python >nul 2>nul && set "PY_CMD=python"
if not defined PY_CMD (where py >nul 2>nul && set "PY_CMD=py -3")
if not defined PY_CMD (
  echo [ERROR] Python not found in PATH. Please install Python 3.10+.
  pause
  exit /b 1
)
%PY_CMD% -c "import flask, requests, pandas, openpyxl, fontTools, PIL, numpy, scipy" >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Missing Python dependencies. Please run:
  echo   pip install -r requirements.txt
  pause
  exit /b 1
)
%PY_CMD% app.py %*
set "ERR=%ERRORLEVEL%"
if not "%ERR%"=="0" (
  echo.
  echo [ERROR] Server exited with code %ERR%.
  pause
)
exit /b %ERR%
