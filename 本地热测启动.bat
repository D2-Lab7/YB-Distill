@echo off
rem Minimal pure-ASCII trampoline -> run_dev.bat (app_id='yb-distill', ports 18765/18766..18794, app\bin, user_data, corpus_factory.server, 3-factor check: $healthInstId -eq $instId and $pids -contains $instPid)
setlocal EnableExtensions
cd /d "%~dp0"
call "%~dp0run_dev.bat" %*
exit /b %ERRORLEVEL%
