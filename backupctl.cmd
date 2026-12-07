@echo off
setlocal
rem Run backupkit without installing it. Requires Python 3.10+ on PATH.
set "PYTHONPATH=%~dp0;%PYTHONPATH%"
python -m backupkit %*
exit /b %ERRORLEVEL%
