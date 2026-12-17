@echo off
rem Start tao from any directory. The workspace is the current directory.
setlocal
if "%~1"=="" goto usage
uv run --project "%~dp0." python -m app.main %* --cwd "%CD%"
exit /b %errorlevel%

:usage
echo Usage: tao serve ^| tao run ^| tao print "..."
exit /b 2
