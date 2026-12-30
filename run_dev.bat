@echo off
chcp 65001 >nul
setlocal EnableExtensions

set "REPO_ROOT=%~dp0"
if "%REPO_ROOT:~-1%"=="\" set "REPO_ROOT=%REPO_ROOT:~0,-1%"
set "USER_DATA_DIR=%REPO_ROOT%\user_data"
set "APP_BIN_DIR=%REPO_ROOT%\app\bin"
set "PY_EXE="
set "MODE=desktop"
set "DO_RESTART=0"
set "PASS_ARGS="

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--headless-server" (
    set "MODE=headless"
    set "PASS_ARGS=%PASS_ARGS% --headless-server"
    shift
    goto parse_args
)
if /I "%~1"=="--restart" (
    set "DO_RESTART=1"
    shift
    goto parse_args
)
set "PASS_ARGS=%PASS_ARGS% %1"
shift
goto parse_args
:args_done

rem 1. Prefer local virtualenv, then bundled app\python, then usable system python
if exist "%REPO_ROOT%\.venv\Scripts\python.exe" (
    set "PY_EXE=%REPO_ROOT%\.venv\Scripts\python.exe"
) else if exist "%REPO_ROOT%\app\python\python.exe" (
    set "PY_EXE=%REPO_ROOT%\app\python\python.exe"
) else (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PY_EXE (
            "%%P" -B -c "import fastapi, uvicorn" >nul 2>nul
            if not errorlevel 1 set "PY_EXE=%%P"
        )
    )
)

if not defined PY_EXE (
    echo [ERROR] No usable Python runtime found ^(with fastapi/uvicorn^).
    echo Please create .venv and run: .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)

rem 2. Prepend app\bin and .venv\Scripts to PATH for this process only
if exist "%REPO_ROOT%\.venv\Scripts" set "PATH=%REPO_ROOT%\.venv\Scripts;%PATH%"
if exist "%APP_BIN_DIR%" set "PATH=%APP_BIN_DIR%;%PATH%"

rem 3. Keep runtime caches and temp files strictly inside user_data\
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

rem 4. Optional --restart: graceful idle-only shutdown after verifying app_id + instance_id + listening PID + wake token
rem    Prefers port 18765 and steps upward across 18766..18794 on conflict via bind_available_socket
if "%DO_RESTART%"=="1" (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $instFile='%USER_DATA_DIR%\tmp\server_instance.json'; $wakeFile='%USER_DATA_DIR%\tmp\instance_wake.key'; if (-not (Test-Path -LiteralPath $instFile)) { exit 0 }; $j = Get-Content -LiteralPath $instFile -Raw | ConvertFrom-Json; $instPid = [int]$j.pid; $instId = [string]$j.instance_id; $port = if ($j.port) { [int]$j.port } else { 18765 }; $url = ([string]$j.url).TrimEnd('/'); if (-not $url -or -not $instId) { exit 0 }; $conns = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $port -State Listen -ErrorAction SilentlyContinue; $pids = @($conns | Select-Object -ExpandProperty OwningProcess -Unique); try { $h = Invoke-RestMethod -Uri ($url + '/api/health') -TimeoutSec 2 } catch { exit 0 }; $healthInstId = [string]$h.instance_id; $isVerifiedOwn = ($h.app_id -eq 'yb-distill' -and $instId -and ($healthInstId -eq $instId) -and $instPid -and ($pids -contains $instPid)); if (-not $isVerifiedOwn) { exit 0 }; if ($j.mode -eq 'desktop' -and (Test-Path -LiteralPath $wakeFile)) { $wt = (Get-Content -LiteralPath $wakeFile -Raw).Trim(); try { $r = Invoke-RestMethod -Uri ($url + '/api/desktop/shutdown') -Method Post -Headers @{ 'X-YB-Wake-Token' = $wt } -TimeoutSec 5; if (-not $r.ok) { Write-Host '[YB-Distill] Active tasks are running; refusing to force-restart.'; exit 2 } } catch { Write-Host '[YB-Distill] Could not gracefully shut down running instance.'; exit 2 }; for ($i=0; $i -lt 50; $i++) { Start-Sleep -Milliseconds 200; if (-not (Get-Process -Id $instPid -ErrorAction SilentlyContinue)) { break } } } else { Write-Host '[YB-Distill] Headless or legacy instance detected; please stop it manually first.'; exit 2 }"
    if errorlevel 2 (
        pause
        exit /b 2
    )
)

cd /d "%REPO_ROOT%"
if "%MODE%"=="headless" (
    echo [YB-Distill] Starting headless server mode...
    "%PY_EXE%" -B -m corpus_factory.server %PASS_ARGS%
    if errorlevel 1 (
        echo [ERROR] YB-Distill headless server exited with code %ERRORLEVEL%.
        pause
        exit /b %ERRORLEVEL%
    )
    exit /b 0
)

echo [YB-Distill] Python: %PY_EXE%
echo [YB-Distill] User Data: %USER_DATA_DIR%
echo [YB-Distill] Launching standalone desktop window...
"%PY_EXE%" -B -m corpus_factory.desktop %PASS_ARGS%
if errorlevel 1 (
    echo [ERROR] YB-Distill desktop shell exited with code %ERRORLEVEL%.
    pause
    exit /b %ERRORLEVEL%
)
