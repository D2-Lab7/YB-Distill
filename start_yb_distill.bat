@echo off
setlocal EnableExtensions

set "REPO_ROOT=%~dp0"
if "%REPO_ROOT:~-1%"=="\" set "REPO_ROOT=%REPO_ROOT:~0,-1%"
if defined CF_USER_DATA_DIR (
    set "USER_DATA_DIR=%CF_USER_DATA_DIR%"
) else (
    set "USER_DATA_DIR=%REPO_ROOT%\user_data"
)
set "APP_BIN_DIR=%REPO_ROOT%\app\bin"
set "VENV_PY=%REPO_ROOT%\.venv\Scripts\python.exe"
set "ENTRY_MOD=corpus_factory.server"
set "NO_PAUSE=0"
set "PASS_ARGS="

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--desktop" (
    set "ENTRY_MOD=corpus_factory.desktop"
    shift
    goto parse_args
)
if /I "%~1"=="--headless-server" (
    set "ENTRY_MOD=corpus_factory.server"
    set "PASS_ARGS=%PASS_ARGS% --headless-server"
    shift
    goto parse_args
)
if /I "%~1"=="--no-pause" (
    set "NO_PAUSE=1"
    shift
    goto parse_args
)
set "PASS_ARGS=%PASS_ARGS% %1"
shift
goto parse_args
:args_done

if exist "%REPO_ROOT%\.venv\Scripts" set "PATH=%REPO_ROOT%\.venv\Scripts;%PATH%"
if exist "%APP_BIN_DIR%" set "PATH=%APP_BIN_DIR%;%PATH%"
if defined PYTHONPATH (
    set "PYTHONPATH=%REPO_ROOT%\app;%PYTHONPATH%"
) else (
    set "PYTHONPATH=%REPO_ROOT%\app"
)
set "PYTHONDONTWRITEBYTECODE=1"
set "CF_USER_DATA_DIR=%USER_DATA_DIR%"
set "HF_HOME=%USER_DATA_DIR%\cache\models\huggingface"
set "HUGGINGFACE_HUB_CACHE=%USER_DATA_DIR%\cache\models\huggingface\hub"
set "MODELSCOPE_CACHE=%USER_DATA_DIR%\cache\models\modelscope"
set "TORCH_HOME=%USER_DATA_DIR%\cache\models\torch"
set "PIP_CACHE_DIR=%USER_DATA_DIR%\cache\pip"
set "TEMP=%USER_DATA_DIR%\tmp"
set "TMP=%USER_DATA_DIR%\tmp"

if not exist "%USER_DATA_DIR%\tmp" mkdir "%USER_DATA_DIR%\tmp"
if not exist "%USER_DATA_DIR%\logs" mkdir "%USER_DATA_DIR%\logs"
if not exist "%USER_DATA_DIR%\cache\models" mkdir "%USER_DATA_DIR%\cache\models"

if not exist "%VENV_PY%" (
    echo [ERROR] Python virtualenv not found: "%VENV_PY%"
    echo Please create .venv and run: .venv\Scripts\pip install -r requirements.txt
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

cd /d "%REPO_ROOT%"
if /I "%ENTRY_MOD%"=="corpus_factory.desktop" goto run_desktop_delegate
"%VENV_PY%" -B -m %ENTRY_MOD% %PASS_ARGS%
set "EXIT_RC=%ERRORLEVEL%"
if not "%EXIT_RC%"=="0" (
    echo [ERROR] YB-Distill exited with code %EXIT_RC%.
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$ud=$env:CF_USER_DATA_DIR; $lp=Join-Path $ud 'logs\desktop_boot.log'; if (Test-Path -LiteralPath $lp) { Write-Host '--- desktop_boot.log (tail 40) ---'; Get-Content -LiteralPath $lp -Tail 40 -Encoding UTF8 }"
    if "%NO_PAUSE%"=="0" pause
    exit /b %EXIT_RC%
)
exit /b 0

:run_desktop_delegate
if "%NO_PAUSE%"=="1" (
    call "%~dp0run_dev.bat" --no-pause %PASS_ARGS%
) else (
    call "%~dp0run_dev.bat" %PASS_ARGS%
)
set "DELEGATE_RC=%ERRORLEVEL%"
exit /b %DELEGATE_RC%
