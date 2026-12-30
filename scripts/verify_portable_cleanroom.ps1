<#
.SYNOPSIS
    Gate 4 裸机净室自动化验收：在中文+空格父目录下的独占 GUID 子目录冷启动实测便携版。
.DESCRIPTION
    安全防护（F01）：
    - 绝不删除调用方传入的 -CleanRoomRoot 父目录，而是在其下新建独占 GUID 子目录并写入归属标记文件；
    - 仅在校验路径归属与归属标记文件匹配后，才在 finally 中清理本轮新建的 GUID 子目录。
    双模式拆分（P1-10）：
    - 默认桌面模式：校验独立窗口就绪（window_ready=true）、端口令牌拦截（无令牌 401）、公开资源 200、单实例唤醒、受控唤醒令牌优雅停机；
    - -HeadlessMode 无头模式：后台拉起并全程透传 --headless-server --no-browser，直接验证 /api/settings、CPU 降级与数据写入。
    C26 真实升级验收（P1-10 & P3-03）：
    - 优先读取 -LegacyZipPath 或 dist/YB-Distill-v1.0.2-win64-portable.zip 构造真实 user_version=1 旧库、文稿、关键帧、卡片、原片与旧挂起记录；
    - 正常停机升级至新版后核验 user_version=2、works 41 列、旧挂起任务迁移与全部关键帧/媒体哈希一致；
    - 脱敏验收报告与回退清单持久化写入 -ReportDir（净室自动清理目录之外）。
#>

[CmdletBinding()]
param(
    [string]$ZipPath = "",
    [string]$CleanRoomRoot = "",
    [string]$LegacyZipPath = "",
    [string]$ReportDir = "",
    [switch]$HeadlessMode
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$InitContent = Get-Content -LiteralPath (Join-Path $RepoRoot "app\corpus_factory\__init__.py") -Raw -Encoding UTF8
$mVer = [regex]::Match($InitContent, '__version__\s*=\s*"([^"]+)"')
$AuthVersion = if ($mVer.Success) { $mVer.Groups[1].Value } else { "1.1.0" }
if ([string]::IsNullOrWhiteSpace($ZipPath)) {
    $ZipPath = Join-Path $RepoRoot "dist\YB-Distill-v$AuthVersion-win64-portable.zip"
}
if (-not (Test-Path -LiteralPath $ZipPath -PathType Leaf)) {
    throw "未找到便携压缩包：$ZipPath"
}
if ([string]::IsNullOrWhiteSpace($LegacyZipPath)) {
    $DefaultLegacy = Join-Path $RepoRoot "dist\YB-Distill-v1.0.2-win64-portable.zip"
    if (Test-Path -LiteralPath $DefaultLegacy -PathType Leaf) {
        $LegacyZipPath = $DefaultLegacy
    }
}
if ([string]::IsNullOrWhiteSpace($ReportDir)) {
    $ReportDir = Join-Path $RepoRoot "user_data\logs\cleanroom_reports"
}
New-Item -ItemType Directory -Path $ReportDir -Force | Out-Null

$ShaFile = "$ZipPath.sha256"
if (-not (Test-Path -LiteralPath $ShaFile -PathType Leaf)) {
    throw "未找到 SHA-256 校验文件：$ShaFile"
}
$ExpectedSha = ((Get-Content -LiteralPath $ShaFile -Raw).Trim() -split "\s+")[0].ToLowerInvariant()
$ActualSha = (Get-FileHash -LiteralPath $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($ActualSha -ne $ExpectedSha) {
    throw "便携包 SHA-256 校验不匹配！expected=$ExpectedSha actual=$ActualSha"
}

if ([string]::IsNullOrWhiteSpace($CleanRoomRoot)) {
    $ParentRoot = [System.IO.Path]::GetFullPath((Join-Path ([System.IO.Path]::GetTempPath()) "净室测试 空间"))
} else {
    $ParentRoot = [System.IO.Path]::GetFullPath($CleanRoomRoot)
}

$RepoFull = [System.IO.Path]::GetFullPath($RepoRoot).TrimEnd('\')
$ParentTrim = $ParentRoot.TrimEnd('\')
if ($ParentTrim -eq [System.IO.Path]::GetPathRoot($ParentRoot).TrimEnd('\')) {
    throw "安全拦截：禁止使用磁盘根目录作为净室父目录：$ParentRoot"
}
if ($ParentTrim.Equals($RepoFull, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "安全拦截：禁止使用项目仓库根目录作为净室父目录：$ParentRoot"
}

New-Item -ItemType Directory -Path $ParentRoot -Force | Out-Null
$RunGuid = [Guid]::NewGuid().ToString("N").Substring(0, 12)
$OwnedRunDir = Join-Path $ParentRoot "cf_cleanroom_$RunGuid"
$OwnerMarker = Join-Path $OwnedRunDir ".cf_cleanroom_owner"
New-Item -ItemType Directory -Path $OwnedRunDir -Force | Out-Null
Set-Content -LiteralPath $OwnerMarker -Value $RunGuid -Encoding Ascii

$MinimalPath = "$env:SystemRoot\System32;$env:SystemRoot;$env:SystemRoot\System32\Wbem;$env:SystemRoot\System32\WindowsPowerShell\v1.0"
$AppRoot = Join-Path $OwnedRunDir "YB-Distill"

function Stop-InstanceByFile([string]$InstanceFile) {
    if (-not (Test-Path -LiteralPath $InstanceFile -PathType Leaf)) { return }
    try {
        $info = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
        if ($info.pid) {
            $targetPid = [int]$info.pid
            $ownedPrefix = [System.IO.Path]::GetFullPath($OwnedRunDir).TrimEnd('\') + '\'
            $procInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $targetPid" -ErrorAction SilentlyContinue
            if ($null -eq $procInfo) { return }
            $exePath = [string]($procInfo.ExecutablePath)
            if ([string]::IsNullOrWhiteSpace($exePath) -or -not ([System.IO.Path]::GetFullPath($exePath).StartsWith($ownedPrefix, [System.StringComparison]::OrdinalIgnoreCase))) {
                Write-Warning "安全拦截：拒绝终止非净室归属进程 PID=$targetPid ($exePath)"
                return
            }
            & taskkill.exe /PID $targetPid /T /F 2>&1 | Out-Null
            Start-Sleep -Milliseconds 500
        }
    } catch { }
}

function Stop-DesktopGracefully([string]$InstanceFile, [string]$WakeFile) {
    if (-not (Test-Path -LiteralPath $InstanceFile -PathType Leaf)) { return }
    try {
        $info = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
        $url = ([string]$info.url).TrimEnd("/")
        $pidVal = [int]$info.pid
        if ([string]$info.mode -eq "desktop" -and (Test-Path -LiteralPath $WakeFile -PathType Leaf) -and $url) {
            $wt = (Get-Content -LiteralPath $WakeFile -Raw).Trim()
            try {
                $r = Invoke-RestMethod -Uri "$url/api/desktop/shutdown" -Method Post -Headers @{ "X-YB-Wake-Token" = $wt } -TimeoutSec 10
                if ($r.ok) {
                    for ($i = 0; $i -lt 75; $i++) {
                        Start-Sleep -Milliseconds 200
                        if (-not (Get-Process -Id $pidVal -ErrorAction SilentlyContinue)) { return }
                    }
                }
            } catch { }
        }
    } catch { }
    Stop-InstanceByFile -InstanceFile $InstanceFile
}

function Run-LauncherClean([string]$ExePath, [string]$WorkDir, [switch]$CaptureErr, [string[]]$ExtraArgs = @(), [string]$UserDataOverride = "") {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $ExePath
    $psi.WorkingDirectory = $WorkDir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    if ($ExtraArgs.Count -gt 0) {
        $psi.Arguments = ($ExtraArgs -join " ")
    }
    $psi.RedirectStandardOutput = [bool]$CaptureErr
    $psi.RedirectStandardError = [bool]$CaptureErr
    $psi.EnvironmentVariables["PATH"] = $MinimalPath
    $psi.EnvironmentVariables["CF_NO_BROWSER"] = "1"
    $psi.EnvironmentVariables["CF_HEADLESS_LAUNCHER"] = "1"
    $psi.EnvironmentVariables["CF_SUPPRESS_BOOT_DIALOG"] = "1"
    $psi.EnvironmentVariables["CUDA_VISIBLE_DEVICES"] = "-1"
    if (-not [string]::IsNullOrWhiteSpace($UserDataOverride)) {
        $psi.EnvironmentVariables["CF_USER_DATA_DIR"] = $UserDataOverride
    }
    $p = [System.Diagnostics.Process]::Start($psi)
    if (-not $p.WaitForExit(35000)) {
        try { $p.Kill() } catch { }
        throw "启动器在 35s 内未退出。"
    }
    $out = if ($CaptureErr) { $p.StandardOutput.ReadToEnd() } else { "" }
    $err = if ($CaptureErr) { $p.StandardError.ReadToEnd() } else { "" }
    return [pscustomobject]@{
        ExitCode = $p.ExitCode
        StdOut   = $out
        StdErr   = $err
    }
}

function Start-HeadlessAndWait([string]$ExePath, [string]$WorkDir, [string]$InstanceFile, [string[]]$ExtraArgs = @("--headless-server", "--no-browser")) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $ExePath
    $psi.WorkingDirectory = $WorkDir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.Arguments = ($ExtraArgs -join " ")
    $psi.EnvironmentVariables["PATH"] = $MinimalPath
    $psi.EnvironmentVariables["CF_NO_BROWSER"] = "1"
    $psi.EnvironmentVariables["CF_HEADLESS_LAUNCHER"] = "1"
    $psi.EnvironmentVariables["CF_SUPPRESS_BOOT_DIALOG"] = "1"
    $psi.EnvironmentVariables["CUDA_VISIBLE_DEVICES"] = "-1"
    $proc = [System.Diagnostics.Process]::Start($psi)
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt 35) {
        if ($proc.HasExited) {
            throw "无头服务进程提前退出（ExitCode=$($proc.ExitCode)）。"
        }
        if (Test-Path -LiteralPath $InstanceFile -PathType Leaf) {
            try {
                $inst = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
                if ($inst.url) {
                    $h = Invoke-RestMethod -Uri ($inst.url.TrimEnd("/") + "/api/health") -TimeoutSec 2
                    if ($h.ok) { return $proc }
                }
            } catch { }
        }
        Start-Sleep -Milliseconds 250
    }
    try { $proc.Kill() } catch { }
    throw "无头服务在 35s 内未就绪。"
}

function Assert-BridgeDllHashes([string]$BaseAppDir, $ExpectedObj) {
    $relMap = [ordered]@{
        "Python.Runtime.dll" = "python\Lib\site-packages\pythonnet\runtime\Python.Runtime.dll"
        "ClrLoader.dll"      = "python\Lib\site-packages\clr_loader\ffi\dlls\amd64\ClrLoader.dll"
        "WebView2Loader.dll" = "python\Lib\site-packages\webview\lib\runtimes\win-x64\native\WebView2Loader.dll"
    }
    foreach ($kv in $relMap.GetEnumerator()) {
        $fp = Join-Path $BaseAppDir $kv.Value
        if (-not (Test-Path -LiteralPath $fp -PathType Leaf)) {
            throw "缺少桌面桥接组件 $($kv.Key)：$fp"
        }
        $act = (Get-FileHash -LiteralPath $fp -Algorithm SHA256).Hash.ToLowerInvariant()
        $exp = ([string]$ExpectedObj.$($kv.Key)).ToLowerInvariant()
        if ([string]::IsNullOrWhiteSpace($exp) -or $act -ne $exp) {
            throw "桌面桥接组件 $($kv.Key) SHA-256 校验失败！expected=$exp actual=$act"
        }
    }
}

try {
    Write-Host "[Gate 4] 1. 已校验 SHA-256 ($ActualSha)，解压至独占目录 $OwnedRunDir..."
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $OwnedRunDir)

    $ExePath = Join-Path $AppRoot "YB-Distill.exe"
    $FirstReadPath = Join-Path $AppRoot "首次使用必读（1分钟上手）.txt"
    $InstanceFile = Join-Path $AppRoot "user_data\tmp\server_instance.json"
    $WakeFile = Join-Path $AppRoot "user_data\tmp\instance_wake.key"
    $LogFile = Join-Path $AppRoot "user_data\logs\launcher.log"
    if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) { throw "解压后缺少 YB-Distill.exe：$ExePath" }
    if (-not (Test-Path -LiteralPath $FirstReadPath -PathType Leaf)) { throw "解压后缺少《首次使用必读（1分钟上手）.txt》：$FirstReadPath" }
    $manifestPath = Join-Path $AppRoot "app\BUILD_MANIFEST.json"
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { throw "解压后缺少 app\BUILD_MANIFEST.json。" }
    $lockPath = Join-Path $PSScriptRoot "portable_build_lock.json"
    if (-not (Test-Path -LiteralPath $lockPath -PathType Leaf)) { throw "缺少版本化构建输入锁定清单：$lockPath" }

    $buildLock = Get-Content -LiteralPath $lockPath -Raw | ConvertFrom-Json
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json

    # P3-01: 净室独立复核 3 个桥接 DLL 哈希
    Assert-BridgeDllHashes -BaseAppDir (Join-Path $AppRoot "app") -ExpectedObj $buildLock.desktop_bridge_sha256
    Assert-BridgeDllHashes -BaseAppDir (Join-Path $AppRoot "app") -ExpectedObj $manifest.desktop_bridge_sha256

    $actualFfmpegSha = (Get-FileHash -LiteralPath (Join-Path $AppRoot "app\bin\ffmpeg.exe") -Algorithm SHA256).Hash.ToLowerInvariant()
    $actualFfprobeSha = (Get-FileHash -LiteralPath (Join-Path $AppRoot "app\bin\ffprobe.exe") -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualFfmpegSha -ne ([string]$buildLock.ffmpeg_sha256).ToLowerInvariant() -or $manifest.ffmpeg_sha256 -ne $actualFfmpegSha) {
        throw "ffmpeg.exe SHA-256 与锁定清单/BUILD_MANIFEST 不一致！"
    }
    if ($actualFfprobeSha -ne ([string]$buildLock.ffprobe_sha256).ToLowerInvariant() -or $manifest.ffprobe_sha256 -ne $actualFfprobeSha) {
        throw "ffprobe.exe SHA-256 与锁定清单/BUILD_MANIFEST 不一致！"
    }
    foreach ($binCheck in @(
        @{ Path = (Join-Path $AppRoot "app\bin\ffmpeg.exe"); Label = "ffmpeg.exe" },
        @{ Path = (Join-Path $AppRoot "app\bin\ffprobe.exe"); Label = "ffprobe.exe" }
    )) {
        $bOut = (& $binCheck.Path -version 2>&1 | Out-String)
        $cfgLn = (($bOut -split "\r?\n" | Where-Object { $_ -like "configuration:*" } | Select-Object -First 1) -replace "^configuration:\s*", "").Trim()
        foreach ($req in $buildLock.required_media_flags) {
            if ($cfgLn -notmatch [regex]::Escape([string]$req)) { throw "$($binCheck.Label) 缺少必需编译标志 $req！" }
        }
        foreach ($forb in $buildLock.forbidden_media_flags) {
            if ($cfgLn -match [regex]::Escape([string]$forb)) { throw "$($binCheck.Label) 包含禁用编译标志 $forb！" }
        }
    }

    $pyCheckExe = Join-Path $AppRoot "app\python\python.exe"
    $actualPkgJson = (& $pyCheckExe -B -c 'import importlib.metadata as m, json; pkgs = sorted(((d.metadata.get(chr(78)+chr(97)+chr(109)+chr(101)) or str()).strip(), d.version) for d in m.distributions() if (d.metadata.get(chr(78)+chr(97)+chr(109)+chr(101)) or str()).strip()); print(json.dumps({k: v for k, v in pkgs}, sort_keys=True))' | Out-String).Trim()
    $actualPkgObj = $actualPkgJson | ConvertFrom-Json
    $aMap = @{}; foreach ($p in $actualPkgObj.PSObject.Properties) { $aMap[$p.Name] = [string]$p.Value }
    $lMap = @{}; foreach ($p in $buildLock.packages.PSObject.Properties) { $lMap[$p.Name] = [string]$p.Value }
    $diffs = @()
    foreach ($k in $lMap.Keys) {
        if (-not $aMap.ContainsKey($k)) { $diffs += "缺失:$k" }
        elseif ($aMap[$k] -ne $lMap[$k]) { $diffs += "漂移:$k($($aMap[$k])!=$($lMap[$k]))" }
    }
    foreach ($k in $aMap.Keys) {
        if (-not $lMap.ContainsKey($k)) { $diffs += "多余:$k" }
    }
    if ($diffs.Count -gt 0) {
        throw "净室实际 Python 依赖与 portable_build_lock.json 不一致：$($diffs -join '; ')"
    }

    # P0-02: Shared authoritative SQLite FTS5 probe (zero PS escaping issues)
    $fts5Out = (& $pyCheckExe -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from corpus_factory.db import verify_fts5_available; sys.exit(0 if verify_fts5_available() else 1)' (Join-Path $AppRoot "app") 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "净室包内 Python SQLite FTS5 不可用：$fts5Out"
    }
    Write-Host "  PASS: BUILD_MANIFEST、3 桥接 DLL、FFmpeg/FFprobe、$($lMap.Count) 个锁定包、SQLite FTS5 全部核验通过"

    Write-Host "[Gate 4] 2. 验证模拟压缩包临时目录拦截..."
    $FakeZipTemp = Join-Path $OwnedRunDir "Temp\7zO9999\YB-Distill"
    New-Item -ItemType Directory -Path $FakeZipTemp -Force | Out-Null
    Copy-Item -LiteralPath $ExePath -Destination (Join-Path $FakeZipTemp "YB-Distill.exe") -Force
    $blockRes = Run-LauncherClean -ExePath (Join-Path $FakeZipTemp "YB-Distill.exe") -WorkDir $FakeZipTemp -CaptureErr
    if ($blockRes.ExitCode -ne 2) { throw "压缩包临时目录未被拦截（ExitCode=$($blockRes.ExitCode)）。" }
    Write-Host "  PASS: 临时压缩包目录拦截（ExitCode=2）"

    Write-Host "[Gate 4] 3. 空 PATH + 无 CUDA 验证（模式：$(if ($HeadlessMode) { 'headless' } else { 'desktop' })）..."
    if ($HeadlessMode) {
        $null = Start-HeadlessAndWait -ExePath $ExePath -WorkDir $AppRoot -InstanceFile $InstanceFile
        $inst1 = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
        $baseUrl = $inst1.url.TrimEnd("/")
        $pid1 = [int]$inst1.pid
        foreach ($assetPath in @("/", "/static/tokens.css", "/static/i18n.js", "/static/assets/mascot.png", "/static/assets/yb_hero.jpg", "/favicon.ico")) {
            $resp = Invoke-WebRequest -Uri "$baseUrl$assetPath" -Method Get -UseBasicParsing -TimeoutSec 5
            if ($resp.StatusCode -ne 200) { throw "静态资源 $assetPath 返回 $($resp.StatusCode)" }
        }
        $initSettings = Invoke-RestMethod -Uri "$baseUrl/api/settings" -Method Get -TimeoutSec 5
        if (@($initSettings.settings.domains).Count -ne 11) { throw "初始专题数量不是 11 个。" }
        $status = Invoke-RestMethod -Uri "$baseUrl/api/system/status" -Method Get -TimeoutSec 10
        if ($status.hardware.effective_device -ne "cpu") { throw "无 CUDA 未平滑降级 CPU。" }
        Write-Host "  PASS: 无头模式全部接口与 CPU 降级通过（pid=$pid1, url=$baseUrl）"
    } else {
        $startRes = Run-LauncherClean -ExePath $ExePath -WorkDir $AppRoot
        if ($startRes.ExitCode -ne 0) { throw "桌面冷启动失败（ExitCode=$($startRes.ExitCode)）。" }
        $inst1 = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
        if (-not [bool]$inst1.window_ready -or [string]$inst1.mode -ne "desktop") {
            throw "桌面冷启动返回 0 但 window_ready/mode 异常！"
        }
        $baseUrl = $inst1.url.TrimEnd("/")
        $pid1 = [int]$inst1.pid
        $health = Invoke-RestMethod -Uri "$baseUrl/api/health" -Method Get -TimeoutSec 5
        if (-not $health.ok) { throw "/api/health 返回非 ok。" }
        # 公开静态资源 200，无令牌裸撞 /api/settings 必须返回 401
        foreach ($assetPath in @("/static/tokens.css", "/static/i18n.js", "/favicon.ico")) {
            $resp = Invoke-WebRequest -Uri "$baseUrl$assetPath" -Method Get -UseBasicParsing -TimeoutSec 5
            if ($resp.StatusCode -ne 200) { throw "公开静态资源 $assetPath 返回 $($resp.StatusCode)" }
        }
        $waitHtml = (Invoke-WebRequest -Uri "$baseUrl/" -Method Get -UseBasicParsing -TimeoutSec 5).Content
        if ($waitHtml -notmatch "正在等待桌面授权") {
            throw "桌面模式无 Cookie 访问 GET / 未返回授权等待页！"
        }
        $got401 = $false
        try {
            Invoke-RestMethod -Uri "$baseUrl/api/settings" -Method Get -TimeoutSec 5 | Out-Null
        } catch {
            if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -eq 401) { $got401 = $true }
        }
        if (-not $got401) { throw "桌面模式无令牌裸请求 /api/settings 未返回 401！" }
        Write-Host "  PASS: 桌面模式独立窗口就绪 + 端口令牌防护生效（401）（pid=$pid1, url=$baseUrl）"
    }

    Write-Host "[Gate 4] 4. 验证空 PATH 下内置 ffmpeg / ffprobe / yt-dlp 可直接执行..."
    $binDir = Join-Path $AppRoot "app\bin"
    foreach ($toolCheck in @(
        @{ Exe = "ffmpeg.exe"; Args = "-version" },
        @{ Exe = "ffprobe.exe"; Args = "-version" },
        @{ Exe = "yt-dlp.exe"; Args = "--version" }
    )) {
        $psiT = New-Object System.Diagnostics.ProcessStartInfo
        $psiT.FileName = Join-Path $binDir $toolCheck.Exe
        $psiT.Arguments = $toolCheck.Args
        $psiT.UseShellExecute = $false
        $psiT.CreateNoWindow = $true
        $psiT.RedirectStandardOutput = $true
        $psiT.RedirectStandardError = $true
        $psiT.EnvironmentVariables["PATH"] = $MinimalPath
        $pt = [System.Diagnostics.Process]::Start($psiT)
        $pt.WaitForExit(15000) | Out-Null
        if ($pt.ExitCode -ne 0) { throw "内置 $($toolCheck.Exe) 执行失败（ExitCode=$($pt.ExitCode)）" }
    }
    Write-Host "  PASS: 内置 ffmpeg / ffprobe / yt-dlp 均正常"

    Write-Host "[Gate 4] 5. 验证二次双击单实例防多开唤醒..."
    if ($HeadlessMode) {
        $wakeRes = Run-LauncherClean -ExePath $ExePath -WorkDir $AppRoot -ExtraArgs @("--headless-server", "--no-browser")
    } else {
        $wakeRes = Run-LauncherClean -ExePath $ExePath -WorkDir $AppRoot
    }
    if ($wakeRes.ExitCode -ne 0) { throw "单实例唤醒返回非 0：$($wakeRes.ExitCode)" }
    $inst2 = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
    if ([int]$inst2.pid -ne $pid1) { throw "单实例防多开失败：PID 变化 ($pid1 -> $($inst2.pid))" }
    Write-Host "  PASS: 单实例唤醒正常（pid 保持 $pid1）"

    if ($HeadlessMode) {
        Stop-InstanceByFile -InstanceFile $InstanceFile
    } else {
        Stop-DesktopGracefully -InstanceFile $InstanceFile -WakeFile $WakeFile
    }

    Write-Host "[Gate 4] 6. C26 真实 v1.0.2 (user_version=1) -> v$AuthVersion 升级、回退清单与关键帧完整性验证..."
    $c26Dir = Join-Path $OwnedRunDir "_c26_upgrade"
    $c26App = Join-Path $c26Dir "YB-Distill"
    $c26Ud = Join-Path $c26App "user_data"
    $usedLegacyZip = $false
    if (-not [string]::IsNullOrWhiteSpace($LegacyZipPath) -and (Test-Path -LiteralPath $LegacyZipPath -PathType Leaf)) {
        [System.IO.Compression.ZipFile]::ExtractToDirectory($LegacyZipPath, $c26Dir)
        $usedLegacyZip = $true
        # 验证旧版在线冲突拦截（ExitCode=11）
        $legacyInst = Join-Path $c26Ud "tmp\server_instance.json"
        $legacyProc = Start-HeadlessAndWait -ExePath (Join-Path $c26App "YB-Distill.exe") -WorkDir $c26App -InstanceFile $legacyInst -ExtraArgs @()
        $conflictRes = Run-LauncherClean -ExePath $ExePath -WorkDir $AppRoot -CaptureErr -UserDataOverride $c26Ud
        if ($conflictRes.ExitCode -ne 11) {
            throw "C26 旧版在线未被拦截（expected=11 actual=$($conflictRes.ExitCode)）"
        }
        Stop-InstanceByFile -InstanceFile $legacyInst
        if (-not $legacyProc.HasExited) { try { $legacyProc.Kill() } catch { } }
        Write-Host "  PASS: C26 旧版存活拦截（ExitCode=11）通过"
    } else {
        New-Item -ItemType Directory -Path (Join-Path $c26Ud "tmp") -Force | Out-Null
    }

    # 构造真实 v1.0.2 user_version=1 旧库 + 业务文稿 + 关键帧 + 卡片 + 原片归档 + 旧版挂起任务
    $kfPath = Join-Path $c26Ud "Corpus_Library\cleanroom_upgrade_lab\_singles\keyframes\c26_001\kf_01.jpg"
    $mdPath = Join-Path $c26Ud "Corpus_Library\cleanroom_upgrade_lab\_singles\raw\20260101_c26_001.md"
    $cardPath = Join-Path $c26Ud "Corpus_Library\cleanroom_upgrade_lab\_singles\distilled\20260101_c26_001_card.md"
    $mediaPath = Join-Path $c26Ud "media_archive\youtube\cleanroom_upgrade_lab\single\c26_001\c26_001.mp4"
    $ckptPath = Join-Path $c26Ud "tmp\checkpoints\c26_job.json"
    $susPath = Join-Path $c26Ud "tmp\suspended_task.json"
    New-Item -ItemType Directory -Path (Split-Path $kfPath), (Split-Path $mdPath), (Split-Path $cardPath), (Split-Path $mediaPath), (Split-Path $ckptPath) -Force | Out-Null
    Set-Content -LiteralPath $kfPath -Value "C26_KF_BYTES" -Encoding Ascii
    Set-Content -LiteralPath $mdPath -Value "---`nwork_uid: youtube:cleanroom_upgrade_lab:single:_singles:c26_001`n---`n# C26 Raw" -Encoding UTF8
    Set-Content -LiteralPath $cardPath -Value "# C26 Distilled Card" -Encoding UTF8
    Set-Content -LiteralPath $mediaPath -Value "C26_MEDIA_BYTES" -Encoding Ascii
    Set-Content -LiteralPath $ckptPath -Value '{"job_id":"c26_job","committed":false}' -Encoding UTF8
    Set-Content -LiteralPath $susPath -Value '{"task_id":"sus_c26_legacy","task_kind":"single_capture","platform":"youtube","payload":{"domain":"cleanroom_upgrade_lab","url":"https://www.youtube.com/watch?v=c26legacy01"},"cursor":{"item_id":"c26legacy01","canonical_url":"https://www.youtube.com/watch?v=c26legacy01"},"suspend_reason":"bot check"}' -Encoding UTF8

    $hKfBefore = (Get-FileHash -LiteralPath $kfPath -Algorithm SHA256).Hash
    $hMdBefore = (Get-FileHash -LiteralPath $mdPath -Algorithm SHA256).Hash
    $hCardBefore = (Get-FileHash -LiteralPath $cardPath -Algorithm SHA256).Hash
    $hMediaBefore = (Get-FileHash -LiteralPath $mediaPath -Algorithm SHA256).Hash
    $hCkptBefore = (Get-FileHash -LiteralPath $ckptPath -Algorithm SHA256).Hash

    # 若旧库不存在，用 Python 构建严格 user_version=1 旧版表结构并写入真实记录
    $dbPath = Join-Path $c26Ud "state.db"
    if (-not (Test-Path -LiteralPath $dbPath -PathType Leaf)) {
        $seedLegacyDb = @'
import sqlite3, sys
from pathlib import Path
dbp = Path(sys.argv[1])
con = sqlite3.connect(str(dbp))
con.execute("CREATE TABLE works (work_uid TEXT PRIMARY KEY, item_id TEXT, platform TEXT, domain TEXT, creator_slug TEXT, harvest_scope TEXT, work_type TEXT, content_type TEXT, canonical_url TEXT, is_top INTEGER DEFAULT 0, publish_ts INTEGER DEFAULT 0, publish_date TEXT DEFAULT '00000000', duration_sec REAL DEFAULT 0, title TEXT DEFAULT '', source_creator TEXT DEFAULT '', digg_count INTEGER DEFAULT 0, collect_count INTEGER DEFAULT 0, comment_count INTEGER DEFAULT 0, share_count INTEGER DEFAULT 0, status TEXT DEFAULT 'completed', content_status TEXT DEFAULT 'ready', subtitle_source TEXT DEFAULT '', vad_speech_ratio REAL DEFAULT 0, transcript_chars INTEGER DEFAULT 0, ocr_status TEXT DEFAULT '', ocr_chars INTEGER DEFAULT 0, keyframe_count INTEGER DEFAULT 1, output_md_path TEXT DEFAULT '', media_archive_rel_path TEXT DEFAULT '', media_retained INTEGER DEFAULT 1, user_note TEXT DEFAULT '', single_perspective TEXT DEFAULT 'domain_lens', error_message TEXT DEFAULT '', created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '')")
con.execute("INSERT INTO works (work_uid,item_id,platform,domain,creator_slug,harvest_scope,work_type,content_type,canonical_url,title,status,output_md_path,media_archive_rel_path,media_retained,keyframe_count) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("youtube:cleanroom_upgrade_lab:single:_singles:c26_001","c26_001","youtube","cleanroom_upgrade_lab","_singles","single","video","visual_demo","https://www.youtube.com/watch?v=c2600100001","C26 Legacy Title","completed","cleanroom_upgrade_lab/_singles/raw/20260101_c26_001.md","youtube/cleanroom_upgrade_lab/single/c26_001/c26_001.mp4",1,1))
con.execute("PRAGMA user_version = 1")
con.commit()
con.close()
'@
        & $pyCheckExe -B -c $seedLegacyDb $dbPath | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "构造 user_version=1 旧库失败！" }
    }

    # 覆盖升级 app/ 与 YB-Distill.exe 至新版 v$AuthVersion
    if (Test-Path -LiteralPath (Join-Path $c26App "app")) { Remove-Item -LiteralPath (Join-Path $c26App "app") -Recurse -Force }
    Copy-Item -LiteralPath (Join-Path $AppRoot "app") -Destination (Join-Path $c26App "app") -Recurse -Force
    Copy-Item -LiteralPath $ExePath -Destination (Join-Path $c26App "YB-Distill.exe") -Force

    # 启动新版触发真实数据库四分支迁移与旧挂起任务重建
    $c26Inst = Join-Path $c26Ud "tmp\server_instance.json"
    $null = Start-HeadlessAndWait -ExePath (Join-Path $c26App "YB-Distill.exe") -WorkDir $c26App -InstanceFile $c26Inst
    Stop-InstanceByFile -InstanceFile $c26Inst

    $verifyScript = 'import sqlite3, json, sys; c=sqlite3.connect(sys.argv[1]); uv=c.execute("PRAGMA user_version").fetchone()[0]; cols=len(c.execute("PRAGMA table_info(works)").fetchall()); w=c.execute("SELECT title, status, output_md_path, keyframe_count FROM works WHERE item_id=?", ("c26_001",)).fetchone(); jobs=c.execute("SELECT count(*) FROM capture_jobs WHERE legacy_task_id=?", ("sus_c26_legacy",)).fetchone()[0]; print(json.dumps({"user_version": uv, "works_cols": cols, "work": list(w) if w else None, "migrated_jobs": jobs}))'
    $c26Out = (& $pyCheckExe -B -c $verifyScript $dbPath 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) { throw "C26 迁移后核验失败：$c26Out" }
    $c26Obj = $c26Out | ConvertFrom-Json
    if ([int]$c26Obj.user_version -ne 2 -or [int]$c26Obj.works_cols -ne 41 -or [int]$c26Obj.migrated_jobs -ne 1) {
        throw "C26 迁移断言未通过：$c26Out"
    }
    if ((Get-FileHash -LiteralPath $kfPath -Algorithm SHA256).Hash -ne $hKfBefore -or
        (Get-FileHash -LiteralPath $mdPath -Algorithm SHA256).Hash -ne $hMdBefore -or
        (Get-FileHash -LiteralPath $cardPath -Algorithm SHA256).Hash -ne $hCardBefore -or
        (Get-FileHash -LiteralPath $mediaPath -Algorithm SHA256).Hash -ne $hMediaBefore -or
        (Get-FileHash -LiteralPath $ckptPath -Algorithm SHA256).Hash -ne $hCkptBefore) {
        throw "C26 升级后文稿/关键帧/卡片/原片/断点 SHA-256 不一致！"
    }

    # P3-03: 持久化脱敏验收报告与完整回退清单（含关键帧与媒体）至净室自动清理目录之外
    $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
    $reportPath = Join-Path $ReportDir "cleanroom_report_$stamp.json"
    $reportObj = [ordered]@{
        generated_at_utc = $stamp
        target_version = $AuthVersion
        mode = if ($HeadlessMode) { "headless" } else { "desktop" }
        used_legacy_zip = $usedLegacyZip
        package_count = $lMap.Count
        fts5_enabled = $true
        c26_user_version_after = [int]$c26Obj.user_version
        c26_works_cols_after = [int]$c26Obj.works_cols
        c26_migrated_legacy_jobs = [int]$c26Obj.migrated_jobs
        rollback_inventory = [ordered]@{
            keyframe_sha256 = $hKfBefore
            raw_md_sha256 = $hMdBefore
            distilled_card_sha256 = $hCardBefore
            media_sha256 = $hMediaBefore
            checkpoint_sha256 = $hCkptBefore
        }
        status = "ALL_PASS"
    }
    [System.IO.File]::WriteAllText($reportPath, ($reportObj | ConvertTo-Json -Depth 5), (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "  PASS: C26 真升级验收通过，持久化脱敏报告已写入：$reportPath"

    Write-Host "============================================================"
    Write-Host "GATE 4 CLEANROOM VERIFICATION: ALL PASS"
    Write-Host "============================================================"
} finally {
    if (Test-Path -LiteralPath (Join-Path $AppRoot "user_data\tmp\server_instance.json")) {
        Stop-DesktopGracefully -InstanceFile (Join-Path $AppRoot "user_data\tmp\server_instance.json") -WakeFile (Join-Path $AppRoot "user_data\tmp\instance_wake.key")
    }
    if (Test-Path -LiteralPath (Join-Path $OwnedRunDir "_c26_upgrade\YB-Distill\user_data\tmp\server_instance.json")) {
        Stop-InstanceByFile -InstanceFile (Join-Path $OwnedRunDir "_c26_upgrade\YB-Distill\user_data\tmp\server_instance.json")
    }
    if (Test-Path -LiteralPath $OwnerMarker -PathType Leaf) {
        $markerVal = (Get-Content -LiteralPath $OwnerMarker -Raw).Trim()
        $ownedFull = [System.IO.Path]::GetFullPath($OwnedRunDir).TrimEnd('\')
        $parentPrefix = $ParentRoot.TrimEnd('\') + '\'
        if ($markerVal -eq $RunGuid -and $ownedFull.StartsWith($parentPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
            Start-Sleep -Milliseconds 300
            Remove-Item -LiteralPath $OwnedRunDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}
