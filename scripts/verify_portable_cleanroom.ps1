<#
.SYNOPSIS
    Gate 4 裸机净室自动化验收：在中文+空格父目录下的独占 GUID 子目录冷启动实测便携版。
.DESCRIPTION
    安全防护（F01）：
    - 绝不删除调用方传入的 -CleanRoomRoot 父目录，而是在其下新建独占 GUID 子目录并写入归属标记文件；
    - 仅在校验路径归属与归属标记文件匹配后，才在 finally 中清理本轮新建的 GUID 子目录。
    验证内容（M08）：
    1. 校验 .zip 的 SHA-256 与配套 .sha256 文件一致；
    2. 模拟压缩包临时目录拦截（ExitCode=2）；
    3. 空 PATH + 无 CUDA 冷启动 YB-Distill.exe，断言 /api/health、静态资产、元宝图标、launcher.log、CPU 降级与内置 CLI；
    4. 二次启动单实例唤醒；
    5. 写入自定义赛道、设置、state.db 记录、media_archive、Corpus_Library 与 checkpoint，覆盖替换 app/ 后重启断言 100% 零损失。
#>

[CmdletBinding()]
param(
    [string]$ZipPath = "",
    [string]$CleanRoomRoot = "",
    [string]$LegacyZipPath = "",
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

# 拒绝危险路径作为父目录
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

function Run-LauncherClean([string]$ExePath, [string]$WorkDir, [switch]$CaptureErr, [string[]]$ExtraArgs = @()) {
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
    $psi.EnvironmentVariables["CUDA_VISIBLE_DEVICES"] = "-1"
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

try {
    Write-Host "[Gate 4] 1. 已校验 SHA-256 ($ActualSha)，解压至独占目录 $OwnedRunDir..."
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $OwnedRunDir)

    $ExePath = Join-Path $AppRoot "YB-Distill.exe"
    $FirstReadPath = Join-Path $AppRoot "首次使用必读（1分钟上手）.txt"
    $InstanceFile = Join-Path $AppRoot "user_data\tmp\server_instance.json"
    $LogFile = Join-Path $AppRoot "user_data\logs\launcher.log"
    if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) {
        throw "解压后缺少 YB-Distill.exe：$ExePath"
    }
    if (-not (Test-Path -LiteralPath $FirstReadPath -PathType Leaf)) {
        throw "解压后缺少《首次使用必读（1分钟上手）.txt》：$FirstReadPath"
    }
    $manifestPath = Join-Path $AppRoot "app\BUILD_MANIFEST.json"
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw "解压后缺少 app\BUILD_MANIFEST.json。"
    }
    $lockPath = Join-Path $PSScriptRoot "portable_build_lock.json"
    if (-not (Test-Path -LiteralPath $lockPath -PathType Leaf)) {
        throw "缺少版本化构建输入锁定清单：$lockPath"
    }
    $buildLock = Get-Content -LiteralPath $lockPath -Raw | ConvertFrom-Json
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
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
    # M3-07: 直接用净室包内 python.exe（禁用字节码缓存）读取实际安装包元数据并与 portable_build_lock.json 1:1 比对
    $pyCheckExe = Join-Path $AppRoot "app\python\python.exe"
    $actualPkgJson = (& $pyCheckExe -B -c "import importlib.metadata as m, json; pkgs = sorted(((d.metadata.get('Name') or '').strip(), d.version) for d in m.distributions() if (d.metadata.get('Name') or '').strip()); print(json.dumps({k: v for k, v in pkgs}, sort_keys=True))" | Out-String).Trim()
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
    $fts5Out = (& $pyCheckExe -B -c "import sqlite3; c=sqlite3.connect(':memory:'); c.execute('CREATE VIRTUAL TABLE temp._fts5_probe USING fts5(content)'); c.execute(\"INSERT INTO temp._fts5_probe VALUES ('yb distill')\"); print('FTS5_OK' if c.execute(\"SELECT count(*) FROM temp._fts5_probe WHERE temp._fts5_probe MATCH 'distill'\").fetchone()[0]==1 else 'FTS5_FAIL')" 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $fts5Out -ne "FTS5_OK") {
        throw "净室包内 Python SQLite FTS5 不可用：$fts5Out"
    }
    Write-Host "  PASS: BUILD_MANIFEST.json 与 portable_build_lock.json（FFmpeg/FFprobe 参数与哈希、$($lMap.Count) 个锁定包 1:1、SQLite FTS5）核验通过"

    Write-Host "[Gate 4] 2. 验证模拟压缩包临时目录拦截..."
    $FakeZipTemp = Join-Path $OwnedRunDir "Temp\7zO9999\YB-Distill"
    New-Item -ItemType Directory -Path $FakeZipTemp -Force | Out-Null
    Copy-Item -LiteralPath $ExePath -Destination (Join-Path $FakeZipTemp "YB-Distill.exe") -Force
    $blockRes = Run-LauncherClean -ExePath (Join-Path $FakeZipTemp "YB-Distill.exe") -WorkDir $FakeZipTemp -CaptureErr
    if ($blockRes.ExitCode -ne 2) {
        throw "压缩包临时目录未被拦截（ExitCode=$($blockRes.ExitCode)）。"
    }
    Write-Host "  PASS: 临时压缩包目录拦截（ExitCode=2）"

    Write-Host "[Gate 4] 3. 空 PATH + 无 CUDA 冷启动 YB-Distill.exe（双模式：默认桌面模式，-HeadlessMode 为无头模式）..."
    $launchArgs = if ($HeadlessMode) { @("--headless-server", "--no-browser") } else { @() }
    $startRes = Run-LauncherClean -ExePath $ExePath -WorkDir $AppRoot -ExtraArgs $launchArgs
    if ($startRes.ExitCode -ne 0) {
        throw "首次冷启动失败（ExitCode=$($startRes.ExitCode)）。"
    }
    if (-not $HeadlessMode) {
        $deskInst = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
        if (-not [bool]$deskInst.window_ready) {
            throw "桌面模式冷启动返回 0 但 window_ready 未置为 true！"
        }
        Write-Host "  PASS: 桌面模式独立窗口就绪 (window_ready=true)"
    }

    $inst1 = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
    $baseUrl = $inst1.url.TrimEnd("/")
    $pid1 = [int]$inst1.pid
    $health = Invoke-RestMethod -Uri "$baseUrl/api/health" -Method Get -TimeoutSec 5
    if (-not $health.ok) { throw "/api/health 返回非 ok。" }
    Write-Host "  PASS: /api/health 200 (pid=$pid1, url=$baseUrl)"

    foreach ($assetPath in @("/", "/static/tokens.css", "/static/i18n.js", "/static/assets/mascot.png", "/static/assets/yb_hero.jpg", "/favicon.ico")) {
        $resp = Invoke-WebRequest -Uri "$baseUrl$assetPath" -Method Get -UseBasicParsing -TimeoutSec 5
        if ($resp.StatusCode -ne 200) { throw "静态资源 $assetPath 返回 $($resp.StatusCode)" }
    }
    $initSettings = Invoke-RestMethod -Uri "$baseUrl/api/settings" -Method Get -TimeoutSec 5
    if (@($initSettings.settings.domains).Count -ne 11) {
        throw "初始专题数量不是 11 个（actual=$(@($initSettings.settings.domains).Count)）"
    }
    Write-Host "  PASS: 首页、tokens.css、i18n.js、mascot.png、yb_hero.jpg、favicon.ico 全部 200 且预置 11 个初始专题"

    $status = Invoke-RestMethod -Uri "$baseUrl/api/system/status" -Method Get -TimeoutSec 10
    if ($status.hardware.effective_device -ne "cpu") {
        throw "无 CUDA 净室环境下未平滑降级至 cpu（actual=$($status.hardware.effective_device)）"
    }
    Write-Host "  PASS: 无 CUDA 平滑降级 CPU（zero DLL crash）"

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
        if ($pt.ExitCode -ne 0) {
            throw "内置 $($toolCheck.Exe) 执行失败（ExitCode=$($pt.ExitCode)）"
        }
    }
    Write-Host "  PASS: 内置 ffmpeg.exe / ffprobe.exe / yt-dlp.exe 在空 PATH 下均正常"

    Write-Host "[Gate 4] 5. 验证二次双击单实例防多开唤醒..."
    $wakeRes = Run-LauncherClean -ExePath $ExePath -WorkDir $AppRoot
    if ($wakeRes.ExitCode -ne 0) { throw "单实例唤醒返回非 0：$($wakeRes.ExitCode)" }
    $inst2 = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
    if ([int]$inst2.pid -ne $pid1) {
        throw "单实例防多开失败：PID 变化 ($pid1 -> $($inst2.pid))"
    }
    $fsLog = [System.IO.File]::Open($LogFile, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    try {
        $srLog = New-Object System.IO.StreamReader($fsLog, [System.Text.Encoding]::UTF8)
        $logText = $srLog.ReadToEnd()
    } finally {
        $fsLog.Close()
    }
    if ($logText -notmatch "唤醒") {
        throw "launcher.log 未记录单实例唤醒事件。"
    }
    Write-Host "  PASS: 单实例唤醒正常（pid 保持 $pid1）"

    Write-Host "[Gate 4] 6. 写入多类活数据并覆盖替换 app/ 验证 100% 零损失升级..."
    $headers = @{ "Host" = ([System.Uri]$baseUrl).Authority; "Content-Type" = "application/json" }
    $domBody = @{ label = "净室升级测试赛道"; slug = "cleanroom_upgrade_lab"; lens_id = "tutorial_skills" } | ConvertTo-Json -Compress
    Invoke-RestMethod -Uri "$baseUrl/api/domains" -Method Post -Headers $headers -Body ([System.Text.Encoding]::UTF8.GetBytes($domBody)) | Out-Null
    $setBody = @{ compute = @{ output_language = "en" } } | ConvertTo-Json -Compress
    Invoke-RestMethod -Uri "$baseUrl/api/settings" -Method Put -Headers $headers -Body ([System.Text.Encoding]::UTF8.GetBytes($setBody)) | Out-Null

    # 写入真实 SQLite 业务记录（works 表 completed 行）并验证通过 HTTP API 可读（显式 UTF-8 避免 PS5.1 编码歧义）
    $pyEmbedded = Join-Path $AppRoot "app\python\python.exe"
    $udPath = Join-Path $AppRoot "user_data"
    $expectedTitle = "cleanroom_sql_title_v1"
    $dbSeedScript = @"
from pathlib import Path
from corpus_factory.db import StateDB
from corpus_factory.models import WorkMetadata
db = StateDB(Path(r'$udPath') / 'state.db')
w = WorkMetadata(
    platform='douyin',
    item_id='cleanroom_sql_001',
    domain='cleanroom_upgrade_lab',
    creator_slug='_singles',
    work_type='video',
    canonical_url='https://www.douyin.com/video/7490000000000099999',
    title='$expectedTitle',
    harvest_scope='single',
)
db.upsert_work(w, status='completed', content_type='speech_standard', output_md_path='cleanroom_upgrade_lab/_singles/raw/sentinel.md')
"@
    $dbSeedOut = (& $pyEmbedded -c $dbSeedScript 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0) {
        throw "写入真实 SQLite 业务记录失败：$dbSeedOut"
    }
    $itemsBefore = Invoke-RestMethod -Uri "$baseUrl/api/items" -Method Get -TimeoutSec 5
    $foundBefore = @($itemsBefore.items | Where-Object { $_.item_id -eq "cleanroom_sql_001" -and $_.title -eq $expectedTitle }).Count -eq 1
    if (-not $foundBefore) {
        throw "升级前 /api/items 未读回刚写入的真实 SQLite 记录！"
    }

    # 写入哨兵原片、知识库文稿与断点文件
    $sentinelMedia = Join-Path $AppRoot "user_data\media_archive\douyin\cleanroom_upgrade_lab\single\sentinel_1\sentinel_1.mp4"
    $sentinelMd = Join-Path $AppRoot "user_data\Corpus_Library\cleanroom_upgrade_lab\_singles\raw\sentinel.md"
    $sentinelCkpt = Join-Path $AppRoot "user_data\tmp\checkpoints\sentinel_job.json"
    New-Item -ItemType Directory -Path (Split-Path $sentinelMedia), (Split-Path $sentinelMd), (Split-Path $sentinelCkpt) -Force | Out-Null
    Set-Content -LiteralPath $sentinelMedia -Value "SENTINEL_MEDIA_BYTES" -Encoding Ascii
    Set-Content -LiteralPath $sentinelMd -Value "# Sentinel Note" -Encoding UTF8
    Set-Content -LiteralPath $sentinelCkpt -Value '{"job_id":"sentinel_job","committed":false}' -Encoding UTF8
    $hMediaBefore = (Get-FileHash -LiteralPath $sentinelMedia -Algorithm SHA256).Hash
    $hMdBefore = (Get-FileHash -LiteralPath $sentinelMd -Algorithm SHA256).Hash
    $hCkptBefore = (Get-FileHash -LiteralPath $sentinelCkpt -Algorithm SHA256).Hash

    Stop-InstanceByFile -InstanceFile $InstanceFile
    $appDir = Join-Path $AppRoot "app"
    $repackTemp = Join-Path $OwnedRunDir "_repack_upgrade"
    Remove-Item -LiteralPath $appDir -Recurse -Force
    [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $repackTemp)
    Move-Item -LiteralPath (Join-Path $repackTemp "YB-Distill\app") -Destination $appDir
    Remove-Item -LiteralPath $repackTemp -Recurse -Force

    $restartRes = Run-LauncherClean -ExePath $ExePath -WorkDir $AppRoot
    if ($restartRes.ExitCode -ne 0) {
        throw "升级覆盖 app/ 后重启失败（ExitCode=$($restartRes.ExitCode)）"
    }
    $inst3 = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
    $url3 = $inst3.url.TrimEnd("/")
    $settingsAfter = Invoke-RestMethod -Uri "$url3/api/settings" -Method Get -TimeoutSec 5
    $hasDomain = @($settingsAfter.settings.domains | Where-Object { $_.slug -eq "cleanroom_upgrade_lab" }).Count -eq 1
    $langAfter = $settingsAfter.settings.compute.output_language
    $itemsAfter = Invoke-RestMethod -Uri "$url3/api/items" -Method Get -TimeoutSec 5
    $foundAfter = @($itemsAfter.items | Where-Object { $_.item_id -eq "cleanroom_sql_001" -and $_.title -eq $expectedTitle -and $_.status -eq "completed" -and $_.output_md_path -eq "cleanroom_upgrade_lab/_singles/raw/sentinel.md" }).Count -eq 1
    $hMediaAfter = (Get-FileHash -LiteralPath $sentinelMedia -Algorithm SHA256).Hash
    $hMdAfter = (Get-FileHash -LiteralPath $sentinelMd -Algorithm SHA256).Hash
    $hCkptAfter = (Get-FileHash -LiteralPath $sentinelCkpt -Algorithm SHA256).Hash
    if (-not $hasDomain -or $langAfter -ne "en" -or -not $foundAfter -or $hMediaAfter -ne $hMediaBefore -or $hMdAfter -ne $hMdBefore -or $hCkptAfter -ne $hCkptBefore) {
        throw "升级覆盖 app/ 后 user_data 数据（含 SQLite 实体记录）不一致！"
    }
    Write-Host "  PASS: 覆盖替换 app/ 后重启，配置/赛道/SQLite实体记录/原片/知识库/断点 100% 完整保留"

    # C26: 生成业务回退清单并核验 SQLite schema user_version == 2 与 41 列
    $schemaOut = (& $pyEmbedded -B -c "import sqlite3, json; c=sqlite3.connect(r'$udPath\state.db'); uv=c.execute('PRAGMA user_version').fetchone()[0]; cols=len(c.execute('PRAGMA table_info(works)').fetchall()); print(json.dumps({'user_version': uv, 'works_cols': cols}))" | Out-String).Trim()
    $schemaObj = $schemaOut | ConvertFrom-Json
    if ([int]$schemaObj.user_version -ne 2 -or [int]$schemaObj.works_cols -ne 41) {
        throw "C26 数据库 Schema 校验失败：$schemaOut"
    }
    $rollbackManifest = Join-Path $OwnedRunDir "rollback_inventory.json"
    $invObj = [ordered]@{
        generated_at_utc = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
        user_version = [int]$schemaObj.user_version
        works_cols = [int]$schemaObj.works_cols
        preserved_media_sha256 = $hMediaAfter
        preserved_md_sha256 = $hMdAfter
        preserved_ckpt_sha256 = $hCkptAfter
    }
    [System.IO.File]::WriteAllText($rollbackManifest, ($invObj | ConvertTo-Json -Depth 4), (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "  PASS: C26 user_version=2, works=41 列, 业务回退清单已落盘"

    if (-not [string]::IsNullOrWhiteSpace($LegacyZipPath) -and (Test-Path -LiteralPath $LegacyZipPath -PathType Leaf)) {
        Write-Host "[Gate 4] 7. C26 真实旧版压缩包升级与旧版在线拦截校验..."
        $legacyDir = Join-Path $OwnedRunDir "_legacy_upgrade"
        [System.IO.Compression.ZipFile]::ExtractToDirectory($LegacyZipPath, $legacyDir)
        $legacyApp = Join-Path $legacyDir "YB-Distill"
        $legacyInst = Join-Path $legacyApp "user_data\tmp\server_instance.json"
        $legacyRes = Run-LauncherClean -ExePath (Join-Path $legacyApp "YB-Distill.exe") -WorkDir $legacyApp
        if ($legacyRes.ExitCode -ne 0) { throw "旧版净室冷启动失败：$($legacyRes.ExitCode)" }
        $newProbe = Join-Path $OwnedRunDir "_new_vs_legacy"
        [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $newProbe)
        $env:CF_USER_DATA_DIR = Join-Path $legacyApp "user_data"
        $conflictRes = Run-LauncherClean -ExePath (Join-Path $newProbe "YB-Distill\YB-Distill.exe") -WorkDir (Join-Path $newProbe "YB-Distill") -CaptureErr
        Remove-Item Env:CF_USER_DATA_DIR -ErrorAction SilentlyContinue
        if ($conflictRes.ExitCode -ne 11) {
            throw "C26 旧版在线未被拦截（expected=11 actual=$($conflictRes.ExitCode)）"
        }
        Stop-InstanceByFile -InstanceFile $legacyInst
        Write-Host "  PASS: C26 旧版存活拦截（ExitCode=11）验证通过"
    }

    Write-Host "============================================================"
    Write-Host "GATE 4 CLEANROOM VERIFICATION: ALL PASS"
    Write-Host "============================================================"
} finally {
    if (Test-Path -LiteralPath (Join-Path $AppRoot "user_data\tmp\server_instance.json")) {
        Stop-InstanceByFile -InstanceFile (Join-Path $AppRoot "user_data\tmp\server_instance.json")
    }
    # F01 严格归属校验：仅删除本轮新建且含匹配标记文件的独占 GUID 子目录，绝不触碰父目录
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
