@echo off
chcp 65001 >nul
setlocal EnableExtensions

set "REPO_ROOT=%~dp0"
if "%REPO_ROOT:~-1%"=="\" set "REPO_ROOT=%REPO_ROOT:~0,-1%"
set "USER_DATA_DIR=%REPO_ROOT%\user_data"
set "APP_BIN_DIR=%REPO_ROOT%\app\bin"
set "PY_EXE="

rem 1. 优先寻址本地虚拟环境，其次内置 app\python，最后系统可用 Python
if exist "%REPO_ROOT%\.venv\Scripts\python.exe" (
    set "PY_EXE=%REPO_ROOT%\.venv\Scripts\python.exe"
) else if exist "%REPO_ROOT%\app\python\python.exe" (
    set "PY_EXE=%REPO_ROOT%\app\python\python.exe"
) else (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PY_EXE (
            "%%P" -c "import fastapi, uvicorn" >nul 2>nul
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

rem 4. 仅在同时核验 app_id + instance_id + listening PID 三要素一致时平滑重启 18765；否则严禁杀进程并自动顺延端口
set "TARGET_PORT=18765"
for /f "usebackq delims=" %%R in (`powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='SilentlyContinue'; $instFile='%USER_DATA_DIR%\tmp\server_instance.json'; $instPid=$null; $instId=''; if (Test-Path -LiteralPath $instFile) { try { $j = Get-Content -LiteralPath $instFile -Raw | ConvertFrom-Json; if ($j.pid) { $instPid = [int]$j.pid }; if ($j.instance_id) { $instId = [string]$j.instance_id } } catch {} }; $port=18765; $conns = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $port -State Listen; if ($conns) { $pids = @($conns | Select-Object -ExpandProperty OwningProcess -Unique); $isYb=$false; $healthInstId=''; try { $h = Invoke-RestMethod -Uri 'http://127.0.0.1:18765/api/health' -TimeoutSec 2; if ($h.app_id -eq 'yb-distill' -and $h.instance_id) { $isYb=$true; $healthInstId=[string]$h.instance_id } } catch {}; $isVerifiedOwn = ($isYb -and $instId -and ($healthInstId -eq $instId) -and $instPid -and ($pids -contains $instPid)); if ($isVerifiedOwn) { & taskkill /PID $instPid /T /F >$null 2>$null; if (Test-Path -LiteralPath $instFile) { Remove-Item -LiteralPath $instFile -Force }; for ($i=0; $i -lt 20; $i++) { Start-Sleep -Milliseconds 200; if (-not (Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $port -State Listen)) { break } }; Write-Output '18765' } else { $free=0; for ($p=18766; $p -le 18795; $p++) { if (-not (Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $p -State Listen)) { $free=$p; break } }; if ($free -gt 0) { Write-Output $free } else { Write-Output '18765' } } } else { Write-Output '18765' }"`) do set "TARGET_PORT=%%R"

set "CF_PORT=%TARGET_PORT%"
cd /d "%REPO_ROOT%"
if not "%TARGET_PORT%"=="18765" (
    echo [YB-Distill] 端口 18765 已被其他程序占用，未终止外部进程，已自动顺延至端口 %TARGET_PORT%。
)
echo [YB-Distill] Python: %PY_EXE%
echo [YB-Distill] User Data: %USER_DATA_DIR%
echo [YB-Distill] 启动控制台：http://127.0.0.1:%CF_PORT% ...
"%PY_EXE%" -B -m corpus_factory.server %*
if errorlevel 1 (
    echo [错误] YB-Distill 异常退出（ExitCode=%ERRORLEVEL%）。
    pause
    exit /b %ERRORLEVEL%
)
