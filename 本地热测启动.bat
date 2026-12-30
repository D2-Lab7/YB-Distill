@echo off
chcp 65001 >nul
setlocal EnableExtensions

set "REPO_ROOT=%~dp0"
if "%REPO_ROOT:~-1%"=="\" set "REPO_ROOT=%REPO_ROOT:~0,-1%"
set "USER_DATA_DIR=%REPO_ROOT%\user_data"
set "APP_BIN_DIR=%REPO_ROOT%\app\bin"
set "PY_EXE="
set "PYW_EXE="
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

rem 1. 优先寻址本地虚拟环境，其次内置 app\python，最后系统可用 Python
if exist "%REPO_ROOT%\.venv\Scripts\python.exe" (
    set "PY_EXE=%REPO_ROOT%\.venv\Scripts\python.exe"
    if exist "%REPO_ROOT%\.venv\Scripts\pythonw.exe" set "PYW_EXE=%REPO_ROOT%\.venv\Scripts\pythonw.exe"
) else if exist "%REPO_ROOT%\app\python\python.exe" (
    set "PY_EXE=%REPO_ROOT%\app\python\python.exe"
    if exist "%REPO_ROOT%\app\python\pythonw.exe" set "PYW_EXE=%REPO_ROOT%\app\python\pythonw.exe"
) else (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PY_EXE (
            "%%P" -B -c "import fastapi, uvicorn" >nul 2>nul
            if not errorlevel 1 set "PY_EXE=%%P"
        )
    )
)

if not defined PY_EXE (
    echo [错误] 未找到包含 fastapi/uvicorn 的可用 Python 环境。
    echo 请先创建虚拟环境并执行: .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)

rem 2. 仅在当前进程挂载 app\bin 与 .venv\Scripts
if exist "%REPO_ROOT%\.venv\Scripts" set "PATH=%REPO_ROOT%\.venv\Scripts;%PATH%"
if exist "%APP_BIN_DIR%" set "PATH=%APP_BIN_DIR%;%PATH%"

rem 3. 缓存与临时文件严格收敛至 user_data\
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

rem 4. 若指定 --restart，仅在三要素核验一致（app_id + instance_id + listening PID）且空闲态时请求平滑优雅停机
rem    默认优先监听 18765，占用时自动顺延 18766..18794（由 bind_available_socket 在 corpus_factory.desktop / corpus_factory.server 执行）
if "%DO_RESTART%"=="1" (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $instFile='%USER_DATA_DIR%\tmp\server_instance.json'; $wakeFile='%USER_DATA_DIR%\tmp\instance_wake.key'; if (-not (Test-Path -LiteralPath $instFile)) { exit 0 }; $j = Get-Content -LiteralPath $instFile -Raw | ConvertFrom-Json; $instPid = [int]$j.pid; $instId = [string]$j.instance_id; $port = if ($j.port) { [int]$j.port } else { 18765 }; $url = ([string]$j.url).TrimEnd('/'); if (-not $url -or -not $instId) { exit 0 }; $conns = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $port -State Listen -ErrorAction SilentlyContinue; $pids = @($conns | Select-Object -ExpandProperty OwningProcess -Unique); try { $h = Invoke-RestMethod -Uri ($url + '/api/health') -TimeoutSec 2 } catch { exit 0 }; $healthInstId = [string]$h.instance_id; $isVerifiedOwn = ($h.app_id -eq 'yb-distill' -and $instId -and ($healthInstId -eq $instId) -and $instPid -and ($pids -contains $instPid)); if (-not $isVerifiedOwn) { exit 0 }; if ($j.mode -eq 'desktop' -and (Test-Path -LiteralPath $wakeFile)) { $wt = (Get-Content -LiteralPath $wakeFile -Raw).Trim(); try { $r = Invoke-RestMethod -Uri ($url + '/api/desktop/shutdown') -Method Post -Headers @{ 'X-YB-Wake-Token' = $wt } -TimeoutSec 5; if (-not $r.ok) { Write-Host '[YB-Distill] 当前仍有活跃任务，已取消自动重启以防丢数据。'; exit 2 } } catch { Write-Host '[YB-Distill] 拒绝强杀未知或忙状态桌面实例。'; exit 2 }; for ($i=0; $i -lt 50; $i++) { Start-Sleep -Milliseconds 200; if (-not (Get-Process -Id $instPid -ErrorAction SilentlyContinue)) { break } } } else { Write-Host '[YB-Distill] 检测到无头或旧版实例，请先手动关闭后再重启。'; exit 2 }"
    if errorlevel 2 (
        pause
        exit /b 2
    )
)

cd /d "%REPO_ROOT%"
if "%MODE%"=="headless" (
    echo [YB-Distill] 启动无头调试服务模式...
    "%PY_EXE%" -B -m corpus_factory.server %PASS_ARGS%
    if errorlevel 1 (
        echo [错误] YB-Distill 无头服务异常退出（ExitCode=%ERRORLEVEL%）。
        pause
        exit /b %ERRORLEVEL%
    )
    exit /b 0
)

echo [YB-Distill] 正在启动独立桌面窗口（若已有同目录实例在线将自动唤醒置顶）...
echo [YB-Distill] Python: %PY_EXE%
echo [YB-Distill] User Data: %USER_DATA_DIR%
"%PY_EXE%" -B -m corpus_factory.desktop %PASS_ARGS%
if errorlevel 1 (
    echo [错误] YB-Distill 桌面壳异常退出（ExitCode=%ERRORLEVEL%）。
    pause
    exit /b %ERRORLEVEL%
)
