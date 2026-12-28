@echo off
setlocal EnableExtensions

set "REPO_ROOT=%~dp0"
if "%REPO_ROOT:~-1%"=="\" set "REPO_ROOT=%REPO_ROOT:~0,-1%"
set "VENV_PY=%REPO_ROOT%\.venv\Scripts\python.exe"
set "USER_DATA_DIR=%REPO_ROOT%\user_data"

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
set "PYTHONPATH=%REPO_ROOT%\app"
"%VENV_PY%" -m corpus_factory.server %*
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] YB-Distill exited with code %ERRORLEVEL%.
    pause
    exit /b %ERRORLEVEL%
)
