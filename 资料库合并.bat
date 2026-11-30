@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
if exist "%~dp0runtime\python.exe" goto bundled
if defined MOVPKG_PYTHON goto custom
python -B "%~dp0desktop_entry.py" --library-merge %*
exit /b %errorlevel%
:custom
"%MOVPKG_PYTHON%" -B "%~dp0desktop_entry.py" --library-merge %*
exit /b %errorlevel%

:bundled
"%~dp0runtime\python.exe" -B "%~dp0desktop_entry.py" --library-merge %*
exit /b %errorlevel%
