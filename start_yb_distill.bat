@echo off
setlocal EnableExtensions

set "REPO_ROOT=%~dp0"
if "%REPO_ROOT:~-1%"=="\" set "REPO_ROOT=%REPO_ROOT:~0,-1%"
set "VENV_PY=%REPO_ROOT%\.venv\Scripts\python.exe"
set "USER_DATA_DIR=%REPO_ROOT%\user_data"
set "ENTRY_MOD=corpus_factory.server"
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
set "PASS_ARGS=%PASS_ARGS% %1"
shift
goto parse_args
:args_done

set "PYTHONPATH=%REPO_ROOT%\app"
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
if not exist "%USER_DATA_DIR%\cache\models" mkdir "%USER_DATA_DIR%\cache\models"

if not exist "%VENV_PY%" (
    echo [ERROR] Python virtualenv not found: "%VENV_PY%"
    echo Please create .venv and run: .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)

cd /d "%REPO_ROOT%"
"%VENV_PY%" -B -m %ENTRY_MOD% %PASS_ARGS%
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] YB-Distill exited with code %ERRORLEVEL%.
    pause
    exit /b %ERRORLEVEL%
)
