@echo off
rem Start learn from any directory. The workspace is the current directory.
setlocal
if "%~1"=="" goto usage
uv run --project "%~dp0." python -m app.main %* --cwd "%CD%"
exit /b %errorlevel%

:usage
echo Usage: learn serve ^| learn run ^| learn print "..."
exit /b 2