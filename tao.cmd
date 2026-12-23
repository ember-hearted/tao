@echo off
uv run --project "%~dp0." python -m app.main %*
exit /b %errorlevel%
