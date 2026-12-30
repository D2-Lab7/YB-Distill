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
set "PY_EXE="
set "PYW_EXE="
set "MODE=desktop"
set "DO_RESTART=0"
set "NO_PAUSE=0"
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
if /I "%~1"=="--no-pause" (
    set "NO_PAUSE=1"
    shift
    goto parse_args
)
set "PASS_ARGS=%PASS_ARGS% %1"
shift
goto parse_args
:args_done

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
    echo [ERROR] No usable Python runtime found ^(with fastapi/uvicorn^).
    echo Please create .venv and run: .venv\Scripts\pip install -r requirements.txt
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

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

rem Prefers port 18765 and steps upward across 18766..18794 on conflict via bind_available_socket
if "%DO_RESTART%"=="1" (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $ud=$env:CF_USER_DATA_DIR; $instFile=Join-Path $ud 'tmp\server_instance.json'; $wakeFile=Join-Path $ud 'tmp\instance_wake.key'; if (-not (Test-Path -LiteralPath $instFile)) { exit 0 }; $j=Get-Content -LiteralPath $instFile -Raw | ConvertFrom-Json; $instPid=[int]$j.pid; $instId=[string]$j.instance_id; $port=if ($j.port) { [int]$j.port } else { 18765 }; $url=([string]$j.url).TrimEnd('/'); if (-not $url -or -not $instId) { exit 0 }; $conns=Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $port -State Listen -ErrorAction SilentlyContinue; $pids=@($conns | Select-Object -ExpandProperty OwningProcess -Unique); try { $h=Invoke-RestMethod -Uri ($url + '/api/health') -TimeoutSec 2 } catch { exit 0 }; $healthInstId=[string]$h.instance_id; $isVerifiedOwn=($h.app_id -eq 'yb-distill' -and $instId -and ($healthInstId -eq $instId) -and $instPid -and ($pids -contains $instPid)); if (-not $isVerifiedOwn) { exit 0 }; if ($j.mode -eq 'desktop' -and (Test-Path -LiteralPath $wakeFile)) { $wt=(Get-Content -LiteralPath $wakeFile -Raw).Trim(); try { $r=Invoke-RestMethod -Uri ($url + '/api/desktop/shutdown') -Method Post -Headers @{ 'X-YB-Wake-Token' = $wt } -TimeoutSec 5; if (-not $r.ok) { Write-Host '[YB-Distill] Active tasks are running; restart aborted to protect data.'; exit 2 } } catch { Write-Host '[YB-Distill] Refused to terminate unknown or busy instance.'; exit 2 }; for ($i=0; $i -lt 75; $i++) { Start-Sleep -Milliseconds 200; if (-not (Get-Process -Id $instPid -ErrorAction SilentlyContinue)) { break } } } else { Write-Host '[YB-Distill] Headless or legacy instance detected; stop it manually first.'; exit 2 }"
    if errorlevel 2 (
        if "%NO_PAUSE%"=="0" pause
        exit /b 2
    )
)

cd /d "%REPO_ROOT%"
if "%MODE%"=="headless" goto run_headless
goto run_desktop

:run_headless
echo [YB-Distill] Starting headless server mode...
"%PY_EXE%" -B -m corpus_factory.server %PASS_ARGS%
set "HEADLESS_RC=%ERRORLEVEL%"
if not "%HEADLESS_RC%"=="0" (
    echo [ERROR] YB-Distill headless server exited with code %HEADLESS_RC%.
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$ud=$env:CF_USER_DATA_DIR; $lp=Join-Path $ud 'logs\desktop_boot.log'; if (-not (Test-Path -LiteralPath $lp)) { $lp=Join-Path $ud 'logs\launcher.log' }; if (Test-Path -LiteralPath $lp) { Write-Host '--- Last 40 log lines ---'; Get-Content -LiteralPath $lp -Tail 40 -Encoding UTF8 }"
    if "%NO_PAUSE%"=="0" pause
    exit /b %HEADLESS_RC%
)
exit /b 0

:run_desktop
set "LAUNCH_PY=%PY_EXE%"
if defined PYW_EXE set "LAUNCH_PY=%PYW_EXE%"
set "CF_REDIRECT_STDIO_TO_LOG=1"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $ud=$env:CF_USER_DATA_DIR; $py=$env:LAUNCH_PY; $repo=$env:REPO_ROOT; $pass=($env:PASS_ARGS -split '\s+' | Where-Object { $_ }); $instFile=Join-Path $ud 'tmp\server_instance.json'; $bootLog=Join-Path $ud 'logs\desktop_boot.log'; $oldLog=Join-Path $ud 'logs\launcher.log'; $waitSec=25; if ($env:CF_BOOT_WAIT_SEC) { [void][int]::TryParse($env:CF_BOOT_WAIT_SEC, [ref]$waitSec) }; if ($waitSec -lt 5) { $waitSec=25 }; $env:CF_BOOT_WAIT_SEC=[string]$waitSec; $deadlineEpoch=([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0) + $waitSec; $env:CF_BOOT_DEADLINE_EPOCH=$deadlineEpoch.ToString('F3', [System.Globalization.CultureInfo]::InvariantCulture); $nonce=[Guid]::NewGuid().ToString('N'); $env:CF_LAUNCH_NONCE=$nonce; $argList=@('-B','-m','corpus_factory.desktop') + $pass; Write-Host ('[YB-Distill] Launching desktop shell: ' + $py); $proc=Start-Process -FilePath $py -ArgumentList $argList -WorkingDirectory $repo -WindowStyle Hidden -PassThru; if ($null -eq $proc) { Write-Host '[ERROR] Failed to start Python desktop process.'; exit 4 }; $sw=[System.Diagnostics.Stopwatch]::StartNew(); while ($sw.Elapsed.TotalSeconds -lt $waitSec) { if (Test-Path -LiteralPath $instFile) { try { $j=Get-Content -LiteralPath $instFile -Raw | ConvertFrom-Json; $matchProc=(([string]$j.launch_nonce -eq $nonce) -or ([int]$j.pid -eq $proc.Id)); if ($matchProc -and ([string]$j.mode -eq 'desktop') -and ([bool]$j.window_ready)) { Write-Host ('[YB-Distill] Desktop window ready at ' + $j.url); exit 0 } } catch { } }; $proc.Refresh(); if ($proc.HasExited) { $rc=$proc.ExitCode; if ($rc -eq 0) { Write-Host '[YB-Distill] Existing desktop window activated.'; exit 0 }; Write-Host ('[ERROR] Desktop process exited early with code ' + $rc); if (Test-Path -LiteralPath $bootLog) { Write-Host '--- desktop_boot.log (tail 40) ---'; Get-Content -LiteralPath $bootLog -Tail 40 -Encoding UTF8 } elseif (Test-Path -LiteralPath $oldLog) { Write-Host '--- launcher.log (tail 40) ---'; Get-Content -LiteralPath $oldLog -Tail 40 -Encoding UTF8 }; exit $rc }; Start-Sleep -Milliseconds 200 }; Write-Host ('[ERROR] Desktop window did not report window_ready within ' + $waitSec + 's.'); if (Test-Path -LiteralPath $bootLog) { Write-Host '--- desktop_boot.log (tail 40) ---'; Get-Content -LiteralPath $bootLog -Tail 40 -Encoding UTF8 } elseif (Test-Path -LiteralPath $oldLog) { Write-Host '--- launcher.log (tail 40) ---'; Get-Content -LiteralPath $oldLog -Tail 40 -Encoding UTF8 }; exit 6"
set "BOOT_RC=%ERRORLEVEL%"
if not "%BOOT_RC%"=="0" (
    echo [ERROR] YB-Distill desktop launch failed with code %BOOT_RC%.
    if "%NO_PAUSE%"=="0" pause
    exit /b %BOOT_RC%
)
exit /b 0
