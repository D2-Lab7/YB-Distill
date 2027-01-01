<#
.SYNOPSIS
    构建 YB-Distill 免安装 Windows x64 便携版（输出至 ./dist/，不入 Git 仓）。
.DESCRIPTION
    - 严禁依赖本机硬编码路径，自动解析 Python、FFmpeg、csc.exe。
    - 版本号强制从 app/corpus_factory/__init__.py::__version__ 单一源读取并校验等于 pyproject.toml。
    - 零 PyTorch 依赖，不捆绑 Chromium（复用本机 Edge/Chrome 与 WebView2 Runtime），压缩包体积目标 < 500 MB。
    - 生成 YB-Distill-v<version>-win64-portable.zip 与 .sha256 校验文件。
#>

[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$FfmpegDir = "",
    [string]$JsRuntimeDir = "",
    [int]$MaxZipMB = 500,
    [switch]$AllowCustomFfmpeg,
    [switch]$AllowCustomJsRuntime
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$InitPyPath = Join-Path $RepoRoot "app\corpus_factory\__init__.py"
$PyProjectPath = Join-Path $RepoRoot "pyproject.toml"
$InitContent = Get-Content -LiteralPath $InitPyPath -Raw -Encoding UTF8
$PyProjContent = Get-Content -LiteralPath $PyProjectPath -Raw -Encoding UTF8
$mInit = [regex]::Match($InitContent, '__version__\s*=\s*"([^"]+)"')
$mPyProj = [regex]::Match($PyProjContent, '(?m)^version\s*=\s*"([^"]+)"')
if (-not $mInit.Success) { throw "无法从 __init__.py 解析 __version__" }
$AuthVersion = $mInit.Groups[1].Value
if (-not $mPyProj.Success -or $mPyProj.Groups[1].Value -ne $AuthVersion) {
    throw "版本一致性校验失败：__init__.py=$AuthVersion 与 pyproject.toml=$($mPyProj.Groups[1].Value) 不一致"
}
if (-not [string]::IsNullOrWhiteSpace($Version) -and $Version -ne $AuthVersion) {
    throw "拒绝通过参数覆盖与 __version__ 不一致的版本号：param=$Version auth=$AuthVersion"
}
$Version = $AuthVersion
$AsmVersion = if ($Version -match '^\d+\.\d+\.\d+$') { "$Version.0" } else { "1.1.3.0" }

$LockPath = Join-Path $PSScriptRoot "portable_build_lock.json"
if (-not (Test-Path -LiteralPath $LockPath -PathType Leaf)) {
    throw "缺少版本化构建输入锁定清单：$LockPath"
}
$BuildLock = Get-Content -LiteralPath $LockPath -Raw | ConvertFrom-Json
$LockSha256 = (Get-FileHash -LiteralPath $LockPath -Algorithm SHA256).Hash.ToLowerInvariant()
$DistDir = Join-Path $RepoRoot "dist"
$BuildGuid = [Guid]::NewGuid().ToString("N").Substring(0, 12)
$BuildWorkDir = Join-Path $DistDir ".cf_build_$BuildGuid"
$BuildOwnerMarker = Join-Path $BuildWorkDir ".cf_build_owner"
$StageRoot = Join-Path $BuildWorkDir "YB-Distill"
$AppOut = Join-Path $StageRoot "app"
$BinOut = Join-Path $AppOut "bin"
$PyOut = Join-Path $AppOut "python"
$UserDataOut = Join-Path $StageRoot "user_data"
$ZipName = "YB-Distill-v$Version-win64-portable.zip"
$ZipPath = Join-Path $DistDir $ZipName
$ShaPath = "$ZipPath.sha256"
$TempZipPath = Join-Path $BuildWorkDir $ZipName
$TempShaPath = "$TempZipPath.sha256"

$VenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPy -PathType Leaf)) {
    throw "未找到项目虚拟环境 Python：$VenvPy"
}

$IconPath = Join-Path $RepoRoot "app\assets\yb_distill.ico"
if (-not (Test-Path -LiteralPath $IconPath -PathType Leaf)) {
    throw "未找到元宝应用图标：$IconPath"
}

# 定位 64 位 .NET Framework csc.exe（零外部编译器依赖）
$FwDir = [System.Runtime.InteropServices.RuntimeEnvironment]::GetRuntimeDirectory()
$CscExe = Join-Path $FwDir "csc.exe"
if (-not (Test-Path -LiteralPath $CscExe -PathType Leaf)) {
    $AltCsc = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    if (Test-Path -LiteralPath $AltCsc -PathType Leaf) {
        $CscExe = $AltCsc
    } else {
        throw "未找到 64 位 csc.exe 编译器，无法构建便携启动器。"
    }
}

# 定位 ffmpeg.exe / ffprobe.exe
if ([string]::IsNullOrWhiteSpace($FfmpegDir)) {
    $ffCmd = Get-Command ffmpeg -ErrorAction SilentlyContinue
    if ($null -eq $ffCmd) {
        throw "未在 PATH 中找到 ffmpeg.exe，请传入 -FfmpegDir 参数。"
    }
    $FfmpegDir = Split-Path -Path $ffCmd.Source -Parent
}
$FfmpegExe = Join-Path $FfmpegDir "ffmpeg.exe"
$FfprobeExe = Join-Path $FfmpegDir "ffprobe.exe"
if (-not (Test-Path -LiteralPath $FfmpegExe -PathType Leaf) -or -not (Test-Path -LiteralPath $FfprobeExe -PathType Leaf)) {
    throw "在 $FfmpegDir 中未同时找到 ffmpeg.exe 与 ffprobe.exe。"
}

# 构建前严格核验 ffmpeg.exe 与 ffprobe.exe 参数及锁定来源哈希（M3-07）
function Assert-MediaBinaryLock([string]$ExePath, [string]$Label, [string]$ExpectedSha) {
    $banner = (& $ExePath -version 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0) {
        throw "构建前校验失败：$Label 执行 -version 返回非零退出码。"
    }
    $cfgLine = (($banner -split "\r?\n" | Where-Object { $_ -like "configuration:*" } | Select-Object -First 1) -replace "^configuration:\s*", "").Trim()
    if ([string]::IsNullOrWhiteSpace($cfgLine)) {
        throw "构建前校验失败：$Label 缺少 configuration 编译参数行。"
    }
    foreach ($req in $BuildLock.required_media_flags) {
        if ($cfgLine -notmatch [regex]::Escape([string]$req)) {
            throw "合规拦截：$Label 缺少必需编译标志 $req。"
        }
    }
    foreach ($forb in $BuildLock.forbidden_media_flags) {
        if ($cfgLine -match [regex]::Escape([string]$forb)) {
            throw "合规拦截：$Label 包含禁用编译标志 $forb，拒绝打包。"
        }
    }
    $actualSha = (Get-FileHash -LiteralPath $ExePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if (-not $AllowCustomFfmpeg -and -not [string]::IsNullOrWhiteSpace($ExpectedSha) -and $actualSha -ne $ExpectedSha.ToLowerInvariant()) {
        throw "构建前来源拦截：$Label SHA-256 与 portable_build_lock.json 不一致（expected=$ExpectedSha, actual=$actualSha）。若确需替换为合规自备构建，请显式传入 -AllowCustomFfmpeg。"
    }
    return [pscustomobject]@{
        VersionLine = (($banner -split "\r?\n" | Select-Object -First 1).Trim())
        ConfigLine  = $cfgLine
        Sha256      = $actualSha
    }
}
$PreFfmpeg = Assert-MediaBinaryLock -ExePath $FfmpegExe -Label "ffmpeg.exe" -ExpectedSha ([string]$BuildLock.ffmpeg_sha256)
$PreFfprobe = Assert-MediaBinaryLock -ExePath $FfprobeExe -Label "ffprobe.exe" -ExpectedSha ([string]$BuildLock.ffprobe_sha256)

# 定位并校验内置 JS Runtime（与 ffmpeg.exe / ffprobe.exe 同级锁定管理）
$JsRuntimeName = [string]$BuildLock.js_runtime_name
$JsRuntimeBinName = [string]$BuildLock.js_runtime_binary
$JsRuntimeVerArg = [string]$BuildLock.js_runtime_version_arg
$JsRuntimeExpectedSha = ([string]$BuildLock.js_runtime_sha256).ToLowerInvariant()
if ([string]::IsNullOrWhiteSpace($JsRuntimeBinName) -or [string]::IsNullOrWhiteSpace($JsRuntimeName)) {
    throw "portable_build_lock.json 缺少 js_runtime_name / js_runtime_binary 配置。"
}
$JsRuntimeExe = ""
if (-not [string]::IsNullOrWhiteSpace($JsRuntimeDir)) {
    $candJs = Join-Path $JsRuntimeDir $JsRuntimeBinName
    if (Test-Path -LiteralPath $candJs -PathType Leaf) { $JsRuntimeExe = $candJs }
} else {
    foreach ($dirCand in @((Join-Path $RepoRoot ".tools\bin"), (Join-Path $RepoRoot "app\bin"))) {
        $candJs = Join-Path $dirCand $JsRuntimeBinName
        if (Test-Path -LiteralPath $candJs -PathType Leaf) {
            $JsRuntimeExe = $candJs
            break
        }
    }
}
if ([string]::IsNullOrWhiteSpace($JsRuntimeExe)) {
    throw "未找到内置 JS Runtime（$JsRuntimeBinName），请放入 .tools/bin/ 或传入 -JsRuntimeDir 参数。"
}
$PreJsSha = (Get-FileHash -LiteralPath $JsRuntimeExe -Algorithm SHA256).Hash.ToLowerInvariant()
if (-not $AllowCustomJsRuntime -and -not [string]::IsNullOrWhiteSpace($JsRuntimeExpectedSha) -and $PreJsSha -ne $JsRuntimeExpectedSha) {
    throw "构建前来源拦截：$JsRuntimeBinName SHA-256 与 portable_build_lock.json 不一致（expected=$JsRuntimeExpectedSha, actual=$PreJsSha）。"
}
$PreJsVerRaw = ((& $JsRuntimeExe $JsRuntimeVerArg 2>&1 | Out-String) -split "\r?\n" | Select-Object -First 1).Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($PreJsVerRaw)) {
    throw "构建前校验失败：$JsRuntimeBinName 执行 $JsRuntimeVerArg 异常（ExitCode=$LASTEXITCODE）。"
}
$mJsVer = [regex]::Match($PreJsVerRaw, '(\d+\.\d+\.\d+)')
if (-not $mJsVer.Success) {
    throw "构建前校验失败：无法从 $JsRuntimeBinName 输出解析语义版本号（$PreJsVerRaw）。"
}
$PreJsVer = $mJsVer.Groups[1].Value
$JsRuntimeExpectedVer = [string]$BuildLock.js_runtime_version
if (-not $AllowCustomJsRuntime -and -not [string]::IsNullOrWhiteSpace($JsRuntimeExpectedVer) -and $PreJsVer -ne $JsRuntimeExpectedVer) {
    throw "构建前版本拦截：$JsRuntimeBinName 版本与 portable_build_lock.json 不一致（expected=$JsRuntimeExpectedVer actual=$PreJsVer）。"
}
$JsLicenseSrc = Join-Path (Split-Path -Path $JsRuntimeExe -Parent) "DENO_LICENSE.txt"
$JsLicenseExpectedSha = ([string]$BuildLock.js_runtime_license_sha256).ToLowerInvariant()
if ($JsRuntimeName -eq "deno") {
    if (-not (Test-Path -LiteralPath $JsLicenseSrc -PathType Leaf)) {
        throw "缺少 Deno MIT 许可文件：$JsLicenseSrc"
    }
    $PreJsLicSha = (Get-FileHash -LiteralPath $JsLicenseSrc -Algorithm SHA256).Hash.ToLowerInvariant()
    if (-not $AllowCustomJsRuntime -and -not [string]::IsNullOrWhiteSpace($JsLicenseExpectedSha) -and $PreJsLicSha -ne $JsLicenseExpectedSha) {
        throw "DENO_LICENSE.txt SHA-256 与 portable_build_lock.json 不一致（expected=$JsLicenseExpectedSha actual=$PreJsLicSha）。"
    }
}

Write-Host "[1/6] 创建本轮独占 GUID 构建暂存目录（绝不触碰既有 dist 目录或历史产物）..."
if (-not (Test-Path -LiteralPath $DistDir)) {
    New-Item -ItemType Directory -Path $DistDir -Force | Out-Null
}
New-Item -ItemType Directory -Path $BuildWorkDir -Force | Out-Null
Set-Content -LiteralPath $BuildOwnerMarker -Value $BuildGuid -Encoding Ascii
New-Item -ItemType Directory -Path $BinOut, $PyOut, $UserDataOut -Force | Out-Null
try {

Write-Host "[2/6] 拷贝业务代码、静态资产与合规文档..."
$SrcApp = Join-Path $RepoRoot "app"
Copy-Item -LiteralPath (Join-Path $SrcApp "corpus_factory") -Destination (Join-Path $AppOut "corpus_factory") -Recurse -Force
Copy-Item -LiteralPath (Join-Path $SrcApp "static") -Destination (Join-Path $AppOut "static") -Recurse -Force
Copy-Item -LiteralPath (Join-Path $SrcApp "assets") -Destination (Join-Path $AppOut "assets") -Recurse -Force
Get-ChildItem -LiteralPath $AppOut -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
Get-ChildItem -LiteralPath $AppOut -Recurse -File | Where-Object { $_.Extension -in @(".pyc", ".pyo") } | Remove-Item -Force

foreach ($doc in @("LICENSE", "THIRD_PARTY_NOTICES.md", "ai.txt", "README.md", "README_EN.md")) {
    $docSrc = Join-Path $RepoRoot $doc
    if (Test-Path -LiteralPath $docSrc -PathType Leaf) {
        Copy-Item -LiteralPath $docSrc -Destination (Join-Path $StageRoot $doc) -Force
    }
}
# 同步 README 引用的 docs/ 架构文档与演示图片，确保便携包离线阅读链接完整可用
$DocsSrc = Join-Path $RepoRoot "docs"
$DocsOut = Join-Path $StageRoot "docs"
if (Test-Path -LiteralPath $DocsSrc -PathType Container) {
    Copy-Item -LiteralPath $DocsSrc -Destination $DocsOut -Recurse -Force
}

# 生成同级 1 分钟新手必读说明（UTF-8 BOM，兼容所有 Windows 记事本）
$FirstReadTxt = @"
YB-Distill（元宝视频知识蒸馏工坊 · D² Lab 出品 · v$Version）
首次使用必读（1 分钟上手）
============================================================

1. 先完整解压到普通文件夹，再双击 YB-Distill.exe
   不要直接在压缩包预览窗口里双击运行，否则无法保存你的知识库和设置。
   （支持中文和空格路径，例如 <你的盘符>/我的工具/YB-Distill/）
   双击后将直接打开独立的 Windows 桌面程序窗口（基于 pywebview + WebView2，
   不再跳转到浏览器标签页；Windows 10/11 系统默认已内置 WebView2 运行环境）。

2. 第一次打开弹出蓝底保护提示怎么办？
   个人开源工具没有购买商业签名证书，Windows 可能会弹出「Windows 已保护你的电脑」。
   点左上角「更多信息」→ 再点下方「仍要运行」就能正常打开（也可以用配套 .sha256 核对压缩包完整性）。

3. 4 步零障碍上手流程与桌面体验
   (1) 确认存储与代理：首次弹窗或「设置 -> 网络代理」可点「一键读取本机代理」
       （代理仅用于 YouTube 和外网 AI，抖音默认走本地直连，不受影响）。
       存储目录选择与文件导出均支持 Windows 原生「选择文件夹」与「另存为」对话框。
   (2) 采集素材与批量容错：抖音单条视频免登录可直接抓；批量抓博主主页建议点顶栏「抖音」胶囊扫码登录。
       YouTube 公开视频配合代理免登即可抓取；遇人机校验或受限视频时点顶栏「YouTube」胶囊，提供双通道任选：
       ① 方式一（弹窗直接登录）：打开隔离浏览器登录，看到头像后无需手动关窗，回软件点同步即可自动保存并收起；
       ② 方式二（日常浏览器导出，遇通行密钥 Passkey / g.co/sc 安全码拦截推荐）：关闭登录窗，在日常已登录
          YouTube 的 Chrome / Edge 安装 Get cookies.txt LOCALLY（Edge 点「获取」即可安装），打开 YouTube
          导出 Netscape 格式 .txt 后顺手关掉该标签页（不要点退出账号），回软件导入即自动校验防呆并续跑。
       批量采集中若遇到单条会员专享、年龄受限、未开播首映、已下架或超时异常，程序会自动单条跳过
       不拖死整批任务；完成后可通过 5 项 KPI 批次战报卡查看人话原因，并使用「一键补抓失败项」。
   (3) 知识蒸馏：
       - 免 API（零接口费）：生成的指令包含本地路径与完整专题规则，需粘给支持读写本地文件的 AI Agent
         （如 Antigravity、Codex、Cursor / Trae、Gemini 桌面端 / CLI、豆包电脑版工作模式、通义千问桌面 Agent）；
         只用网页版聊天的话，可去「3. 知识库与投喂导出」复制初稿文本直接发给 AI。
       - API 自动蒸馏：在「设置 -> API 模型配置」填好 Key 并点击「测试连接」，即可软件内一键出稿。
   (4) 阅览与导出：自己看点「导出带图 Word (.docx)」；喂大模型可选「精简规则包」或「完整资料包」导出 (.md)。
   (5) 关闭窗口与系统托盘：任务运行中点击右上角关闭，可选择「最小化到系统托盘后台运行」或安全停止；
       空闲状态下关闭窗口会自动彻底退出，不留任何后台进程。

4. 内置 11 套深加工预置专题
   涵盖通用干货与随手收藏、编程开发与 AI 工程、金融投研、电商营销、软件 UI 拆解、数码硬件、职场效率、
   备考外语、美食菜谱、健身康复、人文播客；可在「专题管理」中自由重命名、置顶排序、隐藏/显示或安全删除。

5. 从旧版本（v1.0.x / v1.1.0 / v1.1.1）升级到 v$Version（保留全部历史数据）
   升级前务必先彻底退出正在运行的旧版程序。
   解压新版后，仅将新压缩包里的 YB-Distill.exe 与 app 文件夹覆盖到你原来的目录里，
   千万不要删除 user_data 文件夹——你的设置、采集记录、原视频和攒下来的知识库全在里面。
   新版首次启动会自动备份旧数据库（user_data/backups/state_pre_v110_*.db）并无损完成升级迁移。

6. 小贴士
   - 软件完全在你电脑本地运行，没有任何后台遥测统计上报。
   - 更多常见问题请打开软件后点击右上角「使用手册」。
"@
[System.IO.File]::WriteAllText(
    (Join-Path $StageRoot "首次使用必读（1分钟上手）.txt"),
    $FirstReadTxt,
    (New-Object System.Text.UTF8Encoding($true))
)

Write-Host "[3/6] 组装独立精简 Python 运行时（零 PyTorch、无 Chromium、构建前锁定输入）..."
$env:PYTHONDONTWRITEBYTECODE = "1"
$InputPyVer = (& $VenvPy -B -c "import sys; print('.'.join(map(str, sys.version_info[:3])))").Trim()
if ($InputPyVer -ne [string]$BuildLock.python_version_locked) {
    throw "构建前 Python 输入版本与锁定清单不一致：expected=$($BuildLock.python_version_locked) actual=$InputPyVer"
}
$BasePrefix = (& $VenvPy -B -c "import sys; print(sys.base_prefix)").Trim()
$SitePackagesSrc = (& $VenvPy -B -c "import sys, pathlib; print(pathlib.Path(sys.prefix) / 'Lib' / 'site-packages')").Trim()

if (-not (Test-Path -LiteralPath $BasePrefix -PathType Container)) {
    throw "无法定位 Python base_prefix：$BasePrefix"
}

$pySkipDirs = @("tcl", "include", "libs", "Scripts", "Tools", "Doc")
Get-ChildItem -LiteralPath $BasePrefix -Force | ForEach-Object {
    if ($_.PSIsContainer) {
        if ($pySkipDirs -contains $_.Name) { return }
        if ($_.Name -eq "Lib") {
            $libDst = Join-Path $PyOut "Lib"
            New-Item -ItemType Directory -Path $libDst -Force | Out-Null
            $libSkip = @("site-packages", "test", "tkinter", "turtledemo", "idlelib", "ensurepip", "venv", "pydoc_data", "__pycache__")
            Get-ChildItem -LiteralPath $_.FullName -Force | ForEach-Object {
                if ($libSkip -contains $_.Name) { return }
                Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $libDst $_.Name) -Recurse -Force
            }
        } else {
            Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $PyOut $_.Name) -Recurse -Force
        }
    } else {
        if ($_.Name -in @("BUILD", "NEWS.txt")) { return }
        Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $PyOut $_.Name) -Force
    }
}

$SpDst = Join-Path $PyOut "Lib\site-packages"
New-Item -ItemType Directory -Path $SpDst -Force | Out-Null
$ExcludePrefixes = @(
    "torch", "torchaudio", "torchvision",
    "pip", "pytest", "_pytest", "pluggy", "iniconfig", "pygments",
    "setuptools", "wheel", "pkg_resources", "__pycache__",
    "win32comext", "_distutils_hack", "distutils-precedence"
)
Get-ChildItem -LiteralPath $SitePackagesSrc -Force | ForEach-Object {
    $nameLow = $_.Name.ToLowerInvariant()
    $skip = $false
    foreach ($pref in $ExcludePrefixes) {
        if ($nameLow -eq $pref -or $nameLow.StartsWith("$pref-") -or $nameLow.StartsWith("$pref.") -or $nameLow.StartsWith("${pref}_")) {
            $skip = $true
            break
        }
    }
    if ($skip) { return }
    Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $SpDst $_.Name) -Recurse -Force
}

# 删除缓存、测试与包含构建源路径的元数据文件
Get-ChildItem -LiteralPath $PyOut -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
Get-ChildItem -LiteralPath $PyOut -Recurse -File | Where-Object {
    ($_.Extension -in @(".pyc", ".pyo")) -or ($_.Name -in @("direct_url.json", "RECORD", "INSTALLER"))
} | Remove-Item -Force
# 写入纯相对路径 .pth，确保 app/python 启动时能直接导入 app/corpus_factory
Set-Content -LiteralPath (Join-Path $SpDst "corpus_factory.pth") -Value "../../.." -Encoding Ascii
# 校验 proxy_tools (sdist-only dependency) 已离线安装至目标 site-packages
$ProxyToolsCheck = (& $VenvPy -B -c "import os, sys; sp=sys.argv[1]; found=any(x.lower().startswith('proxy_tools') for x in os.listdir(sp)); print('OK' if found else 'MISSING')" $SpDst 2>&1 | Out-String).Trim()
if ($ProxyToolsCheck -ne "OK") {
    throw "依赖缺失：site-packages 中未找到 proxy_tools 模块（sdist 离线包预检失败）。"
}

Write-Host "[4/6] 打包 ffmpeg/ffprobe/$JsRuntimeBinName 与相对路径 yt-dlp.exe 转发器..."
Copy-Item -LiteralPath $FfmpegExe -Destination (Join-Path $BinOut "ffmpeg.exe") -Force
Copy-Item -LiteralPath $FfprobeExe -Destination (Join-Path $BinOut "ffprobe.exe") -Force
Copy-Item -LiteralPath $JsRuntimeExe -Destination (Join-Path $BinOut $JsRuntimeBinName) -Force
if ($JsRuntimeName -eq "deno" -and (Test-Path -LiteralPath $JsLicenseSrc -PathType Leaf)) {
    $LicOutDir = Join-Path $AppOut "licenses"
    New-Item -ItemType Directory -Path $LicOutDir -Force | Out-Null
    Copy-Item -LiteralPath $JsLicenseSrc -Destination (Join-Path $LicOutDir "DENO_LICENSE.txt") -Force
}

$TempBuildDir = Join-Path $BuildWorkDir "_cs_compile"
New-Item -ItemType Directory -Path $TempBuildDir -Force | Out-Null
try {
    $YtShimCs = Join-Path $TempBuildDir "yt_dlp_shim.cs"
    $YtShimTemplate = @'
// === YT_DLP_SHIM_CS_BEGIN ===
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

[assembly: AssemblyTitle("yt-dlp portable shim")]
[assembly: AssemblyCompany("D² Lab")]
[assembly: AssemblyProduct("YB-Distill")]
[assembly: AssemblyCopyright("Copyright (c) 2026-present D² Lab")]
[assembly: AssemblyVersion("__ASM_VERSION__")]

internal static class YtDlpShim
{
    private const int STD_OUTPUT_HANDLE = -11;
    private const int STD_ERROR_HANDLE = -12;

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr GetStdHandle(int nStdHandle);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool WriteFile(
        IntPtr hFile,
        byte[] lpBuffer,
        int nNumberOfBytesToWrite,
        out int lpNumberOfBytesWritten,
        IntPtr lpOverlapped);

    private static string QuoteArg(string arg)
    {
        if (arg.Length == 0) return "\"\"";
        bool needQuote = false;
        foreach (char c in arg)
        {
            if (char.IsWhiteSpace(c) || c == '"') { needQuote = true; break; }
        }
        if (!needQuote) return arg;
        var sb = new StringBuilder();
        sb.Append('"');
        int bs = 0;
        foreach (char c in arg)
        {
            if (c == '\\') { bs++; continue; }
            if (c == '"') { sb.Append('\\', bs * 2 + 1); sb.Append('"'); bs = 0; continue; }
            if (bs > 0) { sb.Append('\\', bs); bs = 0; }
            sb.Append(c);
        }
        if (bs > 0) sb.Append('\\', bs * 2);
        sb.Append('"');
        return sb.ToString();
    }

    private static void PumpStream(Stream src, IntPtr dstHandle, ref int ioError)
    {
        bool dstFailed = (dstHandle == IntPtr.Zero || dstHandle == new IntPtr(-1));
        if (dstFailed)
        {
            Interlocked.Exchange(ref ioError, 1);
        }
        byte[] buf = new byte[65536];
        try
        {
            while (true)
            {
                int n = src.Read(buf, 0, buf.Length);
                if (n <= 0) break;
                if (!dstFailed)
                {
                    int offset = 0;
                    while (offset < n)
                    {
                        byte[] slice = offset == 0 ? buf : new byte[n - offset];
                        if (offset > 0) Buffer.BlockCopy(buf, offset, slice, 0, n - offset);
                        int written = 0;
                        bool ok = WriteFile(dstHandle, slice, n - offset, out written, IntPtr.Zero);
                        if (!ok || written <= 0)
                        {
                            Interlocked.Exchange(ref ioError, 1);
                            dstFailed = true;
                            // Keep draining src to EOF so the child process does not deadlock on a full pipe (M10)
                            break;
                        }
                        offset += written;
                    }
                }
            }
        }
        catch (Exception)
        {
            Interlocked.Exchange(ref ioError, 1);
        }
    }

    private static bool WaitPumpWithErrorCheck(Thread t, ref int outErr, ref int errErr, Process proc, ref bool killFailed)
    {
        while (!t.Join(200))
        {
            if (Volatile.Read(ref outErr) != 0 || Volatile.Read(ref errErr) != 0 || killFailed)
            {
                try
                {
                    if (!proc.HasExited && !proc.WaitForExit(5000))
                    {
                        try { proc.Kill(); } catch { killFailed = true; }
                        if (!proc.WaitForExit(5000)) { killFailed = true; }
                    }
                }
                catch { killFailed = true; }
                return t.Join(5000);
            }
        }
        return true;
    }

    private static int Main(string[] args)
    {
        string binDir = AppDomain.CurrentDomain.BaseDirectory;
        string appDir = Path.GetFullPath(Path.Combine(binDir, ".."));
        string overridePy = Environment.GetEnvironmentVariable("CF_YTDLP_SHIM_PYTHON");
        string pyExe = !string.IsNullOrEmpty(overridePy) ? overridePy : Path.Combine(appDir, "python", "python.exe");
        if (!File.Exists(pyExe))
        {
            Console.Error.WriteLine("[yt-dlp shim] Embedded python not found: " + pyExe);
            return 127;
        }
        var argBuf = new StringBuilder(string.IsNullOrEmpty(overridePy) ? "-B -m yt_dlp" : "-B");
        foreach (string a in args)
        {
            argBuf.Append(' ');
            argBuf.Append(QuoteArg(a));
        }
        var psi = new ProcessStartInfo
        {
            FileName = pyExe,
            Arguments = argBuf.ToString(),
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        psi.EnvironmentVariables["PYTHONUTF8"] = "1";
        psi.EnvironmentVariables["PYTHONUNBUFFERED"] = "1";
        psi.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";
        string cleanBin = binDir.TrimEnd('\\', '/');
        string existingPath = Environment.GetEnvironmentVariable("PATH") ?? "";
        psi.EnvironmentVariables["PATH"] = string.IsNullOrEmpty(existingPath) ? cleanBin : (cleanBin + ";" + existingPath);
        using (var proc = Process.Start(psi))
        {
            if (proc == null)
            {
                Console.Error.WriteLine("[yt-dlp shim] Failed to start embedded python process.");
                return 1;
            }
            IntPtr hOut = GetStdHandle(STD_OUTPUT_HANDLE);
            IntPtr hErr = GetStdHandle(STD_ERROR_HANDLE);
            int outErr = 0;
            int errErr = 0;
            var tOut = new Thread(() => PumpStream(proc.StandardOutput.BaseStream, hOut, ref outErr)) { IsBackground = true };
            var tErr = new Thread(() => PumpStream(proc.StandardError.BaseStream, hErr, ref errErr)) { IsBackground = true };
            tOut.Start();
            tErr.Start();
            bool killFailed = false;
            while (!proc.WaitForExit(200))
            {
                if (Volatile.Read(ref outErr) != 0 || Volatile.Read(ref errErr) != 0)
                {
                    if (!proc.WaitForExit(5000))
                    {
                        try { proc.Kill(); } catch { killFailed = true; }
                        if (!proc.WaitForExit(5000)) { killFailed = true; }
                    }
                    break;
                }
            }
            // Periodic error-checked drain: full EOF wait on healthy streams (RFC C24-B), bounded abort on late I/O error (M10)
            bool outDone = WaitPumpWithErrorCheck(tOut, ref outErr, ref errErr, proc, ref killFailed);
            bool errDone = WaitPumpWithErrorCheck(tErr, ref outErr, ref errErr, proc, ref killFailed);
            int ioFailed = (Volatile.Read(ref outErr) != 0 || Volatile.Read(ref errErr) != 0 || killFailed || !outDone || !errDone) ? 1 : 0;
            if (ioFailed != 0)
            {
                try { Console.Error.WriteLine("[yt-dlp shim] Stream forwarding I/O error occurred."); } catch { }
                return (proc.HasExited && proc.ExitCode != 0) ? proc.ExitCode : 74;
            }
            return proc.HasExited ? proc.ExitCode : 74;
        }
    }
}
// === YT_DLP_SHIM_CS_END ===
'@
    $YtShimTemplate.Replace("__ASM_VERSION__", $AsmVersion) | Set-Content -LiteralPath $YtShimCs -Encoding UTF8

    $YtExeOut = Join-Path $BinOut "yt-dlp.exe"
    & $CscExe /nologo /optimize+ /target:exe /platform:x64 "/out:$YtExeOut" $YtShimCs
    if ($LASTEXITCODE -ne 0) {
        throw "编译 yt-dlp.exe 转发器失败（ExitCode=$LASTEXITCODE）。"
    }

    Write-Host "[5/6] 编译无黑框 GUI 启动器 YB-Distill.exe（含 WebView2 预检、冷启动提示窗与单实例唤醒）..."
    $LauncherCs = Join-Path $TempBuildDir "launcher.cs"
    $LauncherTemplate = @'
// === LAUNCHER_CS_BEGIN ===
using System;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("YB-Distill")]
[assembly: AssemblyDescription("Local-first video knowledge distillation workbench by D² Lab")]
[assembly: AssemblyCompany("D² Lab")]
[assembly: AssemblyProduct("YB-Distill")]
[assembly: AssemblyCopyright("Copyright (c) 2026-present D² Lab")]
[assembly: AssemblyVersion("__ASM_VERSION__")]
[assembly: AssemblyFileVersion("__ASM_VERSION__")]

internal static class YBDistillLauncher
{
    private const string WebView2ClientGuid = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}";
    private const int MinWv2Maj = 86, MinWv2Min = 0, MinWv2Build = 622, MinWv2Patch = 0;
    private const uint FLASHW_TRAY = 0x00000002;
    private const uint FLASHW_TIMERNOFG = 0x0000000C;

    private static readonly Regex ArchiveTempRegex = new Regex(
        @"[\\/]temp[\\/](?:rar\$|7z|wz)[a-z0-9._-]*|\.zip[\\/]|[\\/]inetcache[\\/]",
        RegexOptions.IgnoreCase | RegexOptions.Compiled
    );

    [DllImport("user32.dll")]
    private static extern bool AllowSetForegroundWindow(int dwProcessId);

    [StructLayout(LayoutKind.Sequential)]
    private struct FLASHWINFO
    {
        public uint cbSize;
        public IntPtr hwnd;
        public uint dwFlags;
        public uint uCount;
        public uint dwTimeout;
    }

    [DllImport("user32.dll")]
    private static extern bool FlashWindowEx(ref FLASHWINFO pwfi);

    private static string LogPath;

    private static void Log(string msg)
    {
        try
        {
            if (string.IsNullOrEmpty(LogPath)) return;
            string dir = Path.GetDirectoryName(LogPath);
            if (!Directory.Exists(dir)) Directory.CreateDirectory(dir);
            string line = "[" + DateTimeOffset.Now.ToString("yyyy-MM-ddTHH:mm:sszzz") + "] [launcher] " + msg + Environment.NewLine;
            byte[] data = new UTF8Encoding(false).GetBytes(line);
            using (var fs = new FileStream(LogPath, FileMode.Append, FileAccess.Write, FileShare.ReadWrite))
            {
                fs.Write(data, 0, data.Length);
            }
        }
        catch { }
    }

    private static void ShowGuide(string message, bool isError)
    {
        if (Environment.GetEnvironmentVariable("CF_HEADLESS_LAUNCHER") == "1")
        {
            Console.Error.WriteLine(message);
            return;
        }
        MessageBox.Show(
            message,
            "YB-Distill 启动提示",
            MessageBoxButtons.OK,
            isError ? MessageBoxIcon.Warning : MessageBoxIcon.Information
        );
    }

    private static bool ParseQuad(string raw, out int[] quad)
    {
        quad = null;
        if (string.IsNullOrWhiteSpace(raw)) return false;
        var m = Regex.Match(raw.Trim(), @"^(\d+)\.(\d+)\.(\d+)\.(\d+)$");
        if (!m.Success) return false;
        quad = new[]
        {
            int.Parse(m.Groups[1].Value),
            int.Parse(m.Groups[2].Value),
            int.Parse(m.Groups[3].Value),
            int.Parse(m.Groups[4].Value)
        };
        return true;
    }

    private static int CompareQuad(int[] a, int[] b)
    {
        for (int i = 0; i < 4; i++)
        {
            if (a[i] != b[i]) return a[i].CompareTo(b[i]);
        }
        return 0;
    }

    private static bool CheckWebView2Installed(out string detectedVersion)
    {
        detectedVersion = "";
        if (Environment.GetEnvironmentVariable("CF_FORCE_WEBVIEW2_MISSING") == "1") return false;
        var keys = new[]
        {
            Tuple.Create(Registry.LocalMachine, @"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\" + WebView2ClientGuid),
            Tuple.Create(Registry.LocalMachine, @"SOFTWARE\Microsoft\EdgeUpdate\Clients\" + WebView2ClientGuid),
            Tuple.Create(Registry.CurrentUser, @"Software\Microsoft\EdgeUpdate\Clients\" + WebView2ClientGuid)
        };
        int[] best = null;
        int[] min = new[] { MinWv2Maj, MinWv2Min, MinWv2Build, MinWv2Patch };
        foreach (var pair in keys)
        {
            try
            {
                using (var k = pair.Item1.OpenSubKey(pair.Item2))
                {
                    if (k == null) continue;
                    string pv = Convert.ToString(k.GetValue("pv") ?? "");
                    int[] q;
                    if (ParseQuad(pv, out q) && (best == null || CompareQuad(q, best) > 0))
                    {
                        best = q;
                        detectedVersion = pv.Trim();
                    }
                }
            }
            catch { }
        }
        return best != null && CompareQuad(best, min) >= 0;
    }

    private static string ComputeInstanceId(string userDataDir)
    {
        string norm = Path.GetFullPath(userDataDir).TrimEnd('\\').ToLowerInvariant();
        using (var sha = SHA256.Create())
        {
            byte[] hash = sha.ComputeHash(Encoding.UTF8.GetBytes(norm));
            var sb = new StringBuilder();
            for (int i = 0; i < 8; i++) sb.Append(hash[i].ToString("x2"));
            return sb.ToString();
        }
    }

    private static string JsonField(string json, string key)
    {
        var m = Regex.Match(json, "\"" + Regex.Escape(key) + "\"\\s*:\\s*\"([^\"]*)\"");
        return m.Success ? m.Groups[1].Value : "";
    }

    private static int JsonIntField(string json, string key)
    {
        var m = Regex.Match(json, "\"" + Regex.Escape(key) + "\"\\s*:\\s*(\\d+)");
        int v;
        return m.Success && int.TryParse(m.Groups[1].Value, out v) ? v : 0;
    }

    private static bool JsonBoolField(string json, string key)
    {
        var m = Regex.Match(json, "\"" + Regex.Escape(key) + "\"\\s*:\\s*(true|false)", RegexOptions.IgnoreCase);
        return m.Success && m.Groups[1].Value.Equals("true", StringComparison.OrdinalIgnoreCase);
    }

    private static bool IsInstanceProcessAlive(int pid)
    {
        if (pid <= 0) return false;
        try
        {
            var p = Process.GetProcessById(pid);
            if (p.HasExited) return false;
            string name = (p.ProcessName ?? "").ToLowerInvariant();
            return Regex.IsMatch(name, @"^(pythonw?(\d+(\.\d+)*)?|yb-distill)$");
        }
        catch
        {
            return false;
        }
    }

    private static bool TryActivateDesktop(string baseUrl, string wakeKeyPath, int pid)
    {
        try
        {
            if (!File.Exists(wakeKeyPath)) return false;
            string wakeToken = File.ReadAllText(wakeKeyPath, Encoding.UTF8).Trim();
            if (string.IsNullOrEmpty(wakeToken)) return false;
            bool fgGranted = true;
            if (pid > 0)
            {
                try { fgGranted = AllowSetForegroundWindow(pid); } catch { fgGranted = false; }
            }
            var req = (HttpWebRequest)WebRequest.Create(baseUrl.TrimEnd('/') + "/api/desktop/activate");
            req.Method = "POST";
            req.Timeout = 2500;
            req.ReadWriteTimeout = 2500;
            req.Proxy = null;
            req.ContentLength = 0;
            req.Headers["X-YB-Wake-Token"] = wakeToken;
            using (var resp = (HttpWebResponse)req.GetResponse())
            {
                if (!fgGranted && pid > 0)
                {
                    try
                    {
                        var tp = Process.GetProcessById(pid);
                        if (tp.MainWindowHandle != IntPtr.Zero)
                        {
                            var fi = new FLASHWINFO
                            {
                                cbSize = (uint)Marshal.SizeOf(typeof(FLASHWINFO)),
                                hwnd = tp.MainWindowHandle,
                                dwFlags = FLASHW_TRAY | FLASHW_TIMERNOFG,
                                uCount = 3,
                                dwTimeout = 0
                            };
                            FlashWindowEx(ref fi);
                        }
                    }
                    catch { }
                }
                return resp.StatusCode == HttpStatusCode.OK;
            }
        }
        catch
        {
            return false;
        }
    }

    private static bool CheckHealth(string baseUrl, out string version)
    {
        version = "";
        try
        {
            var req = (HttpWebRequest)WebRequest.Create(baseUrl.TrimEnd('/') + "/api/health");
            req.Timeout = 1000;
            req.ReadWriteTimeout = 1000;
            req.Proxy = null;
            using (var resp = (HttpWebResponse)req.GetResponse())
            using (var sr = new StreamReader(resp.GetResponseStream(), Encoding.UTF8))
            {
                string body = sr.ReadToEnd();
                version = JsonField(body, "version");
                return resp.StatusCode == HttpStatusCode.OK && body.Contains("yb-distill");
            }
        }
        catch
        {
            return false;
        }
    }

    private static bool IsHeadlessRequest(string[] args)
    {
        if (Environment.GetEnvironmentVariable("CF_HEADLESS_SERVER") == "1") return true;
        foreach (string a in args)
        {
            if (string.Equals(a, "--headless-server", StringComparison.OrdinalIgnoreCase)) return true;
        }
        return false;
    }

    private static string QuoteArgs(string[] args)
    {
        var sb = new StringBuilder();
        foreach (string a in args)
        {
            if (sb.Length > 0) sb.Append(' ');
            if (a.IndexOfAny(new[] { ' ', '\t', '"' }) >= 0)
                sb.Append('"').Append(a.Replace("\"", "\\\"")).Append('"');
            else
                sb.Append(a);
        }
        return sb.ToString();
    }

    private static Form CreateSplashForm()
    {
        var form = new Form
        {
            Text = "YB-Distill",
            FormBorderStyle = FormBorderStyle.None,
            StartPosition = FormStartPosition.CenterScreen,
            Size = new Size(340, 112),
            TopMost = true,
            ShowInTaskbar = false,
            BackColor = Color.White
        };
        var title = new Label
        {
            Text = "YB-Distill",
            Font = new Font("Segoe UI", 13F, FontStyle.Bold),
            Location = new Point(22, 20),
            AutoSize = true
        };
        var sub = new Label
        {
            Text = "Starting local desktop workspace...",
            Font = new Font("Segoe UI", 9F, FontStyle.Regular),
            Location = new Point(22, 48),
            AutoSize = true
        };
        var bar = new ProgressBar
        {
            Style = ProgressBarStyle.Marquee,
            MarqueeAnimationSpeed = 24,
            Location = new Point(22, 76),
            Size = new Size(296, 14)
        };
        form.Controls.Add(title);
        form.Controls.Add(sub);
        form.Controls.Add(bar);
        return form;
    }

    [STAThread]
    private static int Main(string[] args)
    {
        string baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        string userDataOverride = Environment.GetEnvironmentVariable("CF_USER_DATA_DIR");
        string userDataDir = string.IsNullOrWhiteSpace(userDataOverride) ? Path.Combine(baseDir, "user_data") : Path.GetFullPath(userDataOverride);
        string logsDir = Path.Combine(userDataDir, "logs");
        string tmpDir = Path.Combine(userDataDir, "tmp");
        string instanceFile = Path.Combine(tmpDir, "server_instance.json");
        string wakeKeyFile = Path.Combine(tmpDir, "instance_wake.key");
        LogPath = Path.Combine(logsDir, "launcher.log");

        bool headlessMode = IsHeadlessRequest(args);

        // 1. Archive temp directory guard (ExitCode=2)
        if (ArchiveTempRegex.IsMatch(baseDir))
        {
            ShowGuide(
                "检测到您正在压缩包临时目录内直接双击运行 YB-Distill。\n\n"
                + "请先将压缩包完整解压到一个独立的普通文件夹，再双击 YB-Distill.exe 启动。",
                true
            );
            return 2;
        }

        // 2. Writability guard (ExitCode=2)
        try
        {
            Directory.CreateDirectory(logsDir);
            Directory.CreateDirectory(tmpDir);
            string probe = Path.Combine(userDataDir, ".write_probe_" + Process.GetCurrentProcess().Id);
            File.WriteAllText(probe, "ok", Encoding.UTF8);
            File.Delete(probe);
        }
        catch (Exception ex)
        {
            ShowGuide("当前目录没有写入权限：" + userDataDir + "\n错误：" + ex.Message, true);
            return 2;
        }

        // 3. Headless pre-flight bypass: skip WebView2 check and launch server.py directly
        string pyDir = Path.Combine(baseDir, "app", "python");
        string pywExe = Path.Combine(pyDir, "pythonw.exe");
        string pyConsoleExe = Path.Combine(pyDir, "python.exe");
        if (headlessMode)
        {
            if (!File.Exists(pyConsoleExe))
            {
                ShowGuide("缺少内置运行时：" + pyConsoleExe, true);
                return 3;
            }
            var hPsi = new ProcessStartInfo
            {
                FileName = pyConsoleExe,
                Arguments = "-B -m corpus_factory.server " + QuoteArgs(args),
                WorkingDirectory = baseDir,
                UseShellExecute = false,
                CreateNoWindow = true
            };
            hPsi.EnvironmentVariables["CF_USER_DATA_DIR"] = userDataDir;
            hPsi.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";
            hPsi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            try
            {
                using (var hp = Process.Start(hPsi))
                {
                    if (hp == null) return 4;
                    hp.WaitForExit();
                    return hp.ExitCode;
                }
            }
            catch (Exception ex)
            {
                Log("headless launch failed: " + ex.Message);
                return 4;
            }
        }

        // 4. WebView2 Runtime 4-segment version check >= 86.0.622.0 (ExitCode=10)
        string wv2Ver;
        if (!CheckWebView2Installed(out wv2Ver))
        {
            string msg = "未检测到可用的 Microsoft Edge WebView2 Runtime（需要 >= 86.0.622.0）。\n请安装后重新启动 YB-Distill。";
            Log(msg);
            ShowGuide(msg, true);
            return 10;
        }

        // 5. Legacy / conflicting active instance check BEFORE launching or taking lock (ExitCode=11)
        string instanceId = ComputeInstanceId(userDataDir);
        if (File.Exists(instanceFile))
        {
            try
            {
                string rawInst = File.ReadAllText(instanceFile, Encoding.UTF8);
                int instPid = JsonIntField(rawInst, "pid");
                string instUrl = JsonField(rawInst, "url");
                string instMode = JsonField(rawInst, "mode");
                string instVer = JsonField(rawInst, "version");
                if (IsInstanceProcessAlive(instPid))
                {
                    bool isV110Desktop = string.Equals(instMode, "desktop", StringComparison.OrdinalIgnoreCase) && !instVer.StartsWith("1.0.");
                    if (isV110Desktop && !string.IsNullOrEmpty(instUrl) && TryActivateDesktop(instUrl, wakeKeyFile, instPid))
                    {
                        Log("唤醒运行中的桌面实例：" + instUrl);
                        return 0;
                    }
                    string conflictMsg = "LEGACY_INSTANCE_ACTIVE: 检测到已有旧版或冲突实例在线 (PID=" + instPid + ", mode=" + instMode + ")，请先关闭后再启动。";
                    Log(conflictMsg);
                    ShowGuide(conflictMsg, true);
                    return 11;
                }
            }
            catch (Exception ex)
            {
                Log("读取实例文件提示：" + ex.Message);
            }
        }

        // P0-01: Short-lived boot serialization mutex ONLY.
        // Runtime instance mutex Local\YBDistill_<instance_id> is owned exclusively by Python desktop.py.
        bool createdNew;
        using (var bootMutex = new Mutex(true, "Local\\YBDistill_Boot_" + instanceId, out createdNew))
        {
            if (!createdNew)
            {
                for (int i = 0; i < 100; i++)
                {
                    if (File.Exists(instanceFile))
                    {
                        try
                        {
                            string rawInst = File.ReadAllText(instanceFile, Encoding.UTF8);
                            string instUrl = JsonField(rawInst, "url");
                            string instMode = JsonField(rawInst, "mode");
                            int instPid = JsonIntField(rawInst, "pid");
                            bool winReady = JsonBoolField(rawInst, "window_ready");
                            if (string.Equals(instMode, "desktop", StringComparison.OrdinalIgnoreCase) && winReady && TryActivateDesktop(instUrl, wakeKeyFile, instPid))
                            {
                                Log("唤醒启动中桌面实例：" + instUrl);
                                return 0;
                            }
                            if (!string.Equals(instMode, "desktop", StringComparison.OrdinalIgnoreCase) && IsInstanceProcessAlive(instPid))
                            {
                                return 11;
                            }
                        }
                        catch { }
                    }
                    Thread.Sleep(250);
                }
                return 11;
            }

            string overridePy = Environment.GetEnvironmentVariable("CF_LAUNCHER_PYTHON");
            string targetPy = !string.IsNullOrEmpty(overridePy) ? overridePy : (File.Exists(pywExe) ? pywExe : pyConsoleExe);
            if (!File.Exists(targetPy))
            {
                string msg = "缺少内置运行时：" + targetPy;
                Log(msg);
                ShowGuide(msg, true);
                return 3;
            }

            string appDir = Path.Combine(baseDir, "app");
            string binDir = Path.Combine(appDir, "bin");
            string launchNonce = Guid.NewGuid().ToString("N");
            var psi = new ProcessStartInfo
            {
                FileName = targetPy,
                Arguments = "-B -m corpus_factory.desktop",
                WorkingDirectory = baseDir,
                UseShellExecute = false,
                CreateNoWindow = true
            };
            double bootWaitSec = 25.0;
            string envWait = Environment.GetEnvironmentVariable("CF_BOOT_WAIT_SEC");
            double parsedWait;
            if (!string.IsNullOrEmpty(envWait) && double.TryParse(envWait, NumberStyles.Float, CultureInfo.InvariantCulture, out parsedWait) && parsedWait >= 5.0)
            {
                bootWaitSec = parsedWait;
            }
            double deadlineEpoch = (DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds + bootWaitSec;
            psi.EnvironmentVariables["CF_BOOT_WAIT_SEC"] = bootWaitSec.ToString("0.###", CultureInfo.InvariantCulture);
            psi.EnvironmentVariables["CF_BOOT_DEADLINE_EPOCH"] = deadlineEpoch.ToString("F3", CultureInfo.InvariantCulture);
            psi.EnvironmentVariables["CF_REDIRECT_STDIO_TO_LOG"] = "1";
            psi.EnvironmentVariables["CF_USER_DATA_DIR"] = userDataDir;
            psi.EnvironmentVariables["CF_LAUNCH_NONCE"] = launchNonce;
            psi.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            string prevPyPath = psi.EnvironmentVariables["PYTHONPATH"] ?? "";
            psi.EnvironmentVariables["PYTHONPATH"] = string.IsNullOrEmpty(prevPyPath) ? appDir : (appDir + ";" + prevPyPath);
            psi.EnvironmentVariables["PATH"] = binDir + ";" + (psi.EnvironmentVariables["PATH"] ?? "");

            Log("正在拉起桌面主进程：" + targetPy + " -B -m corpus_factory.desktop (wv2=" + wv2Ver + ")");
            Process proc;
            try
            {
                proc = Process.Start(psi);
                if (proc == null) return 4;
            }
            catch (Exception ex)
            {
                Log("启动桌面主进程失败：" + ex.Message);
                ShowGuide("启动桌面主进程失败：" + ex.Message, true);
                return 4;
            }

            int exitResult = 6;
            bool showSplash = Environment.GetEnvironmentVariable("CF_HEADLESS_LAUNCHER") != "1";
            var sw = Stopwatch.StartNew();

            if (!showSplash)
            {
                while (sw.Elapsed.TotalSeconds < bootWaitSec)
                {
                    if (proc.HasExited)
                    {
                        exitResult = proc.ExitCode != 0 ? proc.ExitCode : 5;
                        break;
                    }
                    if (File.Exists(instanceFile))
                    {
                        try
                        {
                            string raw = File.ReadAllText(instanceFile, Encoding.UTF8);
                            int readyPid = JsonIntField(raw, "pid");
                            string readyNonce = JsonField(raw, "launch_nonce");
                            string readyUrl = JsonField(raw, "url");
                            bool winReady = JsonBoolField(raw, "window_ready");
                            string hv;
                            bool matchProc = (string.Equals(readyNonce, launchNonce, StringComparison.OrdinalIgnoreCase) || readyPid == proc.Id);
                            if (matchProc && winReady && !string.IsNullOrEmpty(readyUrl) && CheckHealth(readyUrl, out hv))
                            {
                                exitResult = 0;
                                break;
                            }
                        }
                        catch { }
                    }
                    Thread.Sleep(200);
                }
                if (exitResult != 0)
                {
                    ShowGuide("桌面启动未就绪（ExitCode=" + exitResult + "），请查看日志：" + LogPath, true);
                }
                return exitResult;
            }

            // Non-blocking 200ms WinForms Timer splash window (RFC G-6)
            using (var splash = CreateSplashForm())
            using (var timer = new System.Windows.Forms.Timer { Interval = 200 })
            {
                timer.Tick += (s, e) =>
                {
                    if (proc.HasExited)
                    {
                        exitResult = proc.ExitCode != 0 ? proc.ExitCode : 5;
                        timer.Stop();
                        splash.Close();
                        return;
                    }
                    if (File.Exists(instanceFile))
                    {
                        try
                        {
                            string raw = File.ReadAllText(instanceFile, Encoding.UTF8);
                            int readyPid = JsonIntField(raw, "pid");
                            string readyNonce = JsonField(raw, "launch_nonce");
                            string readyUrl = JsonField(raw, "url");
                            bool winReady = JsonBoolField(raw, "window_ready");
                            string hv;
                            bool matchProc = (string.Equals(readyNonce, launchNonce, StringComparison.OrdinalIgnoreCase) || readyPid == proc.Id);
                            if (matchProc && winReady && !string.IsNullOrEmpty(readyUrl) && CheckHealth(readyUrl, out hv))
                            {
                                exitResult = 0;
                                timer.Stop();
                                splash.Close();
                                return;
                            }
                        }
                        catch { }
                    }
                    if (sw.Elapsed.TotalSeconds >= bootWaitSec)
                    {
                        exitResult = 6;
                        timer.Stop();
                        splash.Close();
                    }
                };
                timer.Start();
                Application.Run(splash);
            }
            if (exitResult != 0)
            {
                ShowGuide("桌面启动未就绪（ExitCode=" + exitResult + "），请查看日志：" + LogPath, true);
            }
            return exitResult;
        }
    }
}
// === LAUNCHER_CS_END ===
'@
    $LauncherTemplate.Replace("__ASM_VERSION__", $AsmVersion) | Set-Content -LiteralPath $LauncherCs -Encoding UTF8

    $LauncherOut = Join-Path $StageRoot "YB-Distill.exe"
    & $CscExe /nologo /optimize+ /target:winexe /platform:x64 "/win32icon:$IconPath" "/out:$LauncherOut" /r:System.Windows.Forms.dll /r:System.Drawing.dll $LauncherCs
    if ($LASTEXITCODE -ne 0) {
        throw "编译 YB-Distill.exe 启动器失败（ExitCode=$LASTEXITCODE）。"
    }
} finally {
    if (Test-Path -LiteralPath $TempBuildDir) {
        Remove-Item -LiteralPath $TempBuildDir -Recurse -Force
    }
}

Write-Host "[6/6] 生成构建清单、校验锁定依赖、彻底清理字节码、压缩并扫描最终发布物..."
$env:PYTHONDONTWRITEBYTECODE = "1"
$BuiltPyExe = Join-Path $PyOut "python.exe"
$PyVerStr = (& $BuiltPyExe -B -c "import sys; print('.'.join(map(str, sys.version_info[:3])))").Trim()
if ($PyVerStr -ne [string]$BuildLock.python_version_locked) {
    throw "Python 运行时版本不符合锁定精确版本 $($BuildLock.python_version_locked)：actual=$PyVerStr"
}
$PkgJson = (& $BuiltPyExe -B -c "import importlib.metadata as m, json; pkgs = sorted(((d.metadata.get('Name') or '').strip(), d.version) for d in m.distributions() if (d.metadata.get('Name') or '').strip()); print(json.dumps({k: v for k, v in pkgs}, sort_keys=True))" | Out-String).Trim()
$PkgObj = $PkgJson | ConvertFrom-Json

# M3-07: 强制比对打包后的全部 Python 依赖与 portable_build_lock.json 1:1 精确一致！
$actualMap = @{}
foreach ($p in $PkgObj.PSObject.Properties) { $actualMap[$p.Name] = [string]$p.Value }
$lockedMap = @{}
foreach ($p in $BuildLock.packages.PSObject.Properties) { $lockedMap[$p.Name] = [string]$p.Value }
$depMismatches = New-Object System.Collections.Generic.List[string]
foreach ($k in $lockedMap.Keys) {
    if (-not $actualMap.ContainsKey($k)) { $depMismatches.Add("缺失:$k==$($lockedMap[$k])") }
    elseif ($actualMap[$k] -ne $lockedMap[$k]) { $depMismatches.Add("版本漂移:$k(lock=$($lockedMap[$k]),actual=$($actualMap[$k]))") }
}
foreach ($k in $actualMap.Keys) {
    if (-not $lockedMap.ContainsKey($k)) { $depMismatches.Add("多余:$k==$($actualMap[$k])") }
}
if ($depMismatches.Count -gt 0) {
    throw "依赖锁定校验失败（请同步更新并审签 portable_build_lock.json）：$($depMismatches -join '; ')"
}

$BinFfmpeg = Assert-MediaBinaryLock -ExePath (Join-Path $BinOut "ffmpeg.exe") -Label "app/bin/ffmpeg.exe" -ExpectedSha ([string]$BuildLock.ffmpeg_sha256)
$BinFfprobe = Assert-MediaBinaryLock -ExePath (Join-Path $BinOut "ffprobe.exe") -Label "app/bin/ffprobe.exe" -ExpectedSha ([string]$BuildLock.ffprobe_sha256)
$BinJsPath = Join-Path $BinOut $JsRuntimeBinName
if (-not (Test-Path -LiteralPath $BinJsPath -PathType Leaf)) {
    throw "构建门禁失败：缺少内置 JS Runtime $BinJsPath"
}
$BinJsSha = (Get-FileHash -LiteralPath $BinJsPath -Algorithm SHA256).Hash.ToLowerInvariant()
if (-not $AllowCustomJsRuntime -and -not [string]::IsNullOrWhiteSpace($JsRuntimeExpectedSha) -and $BinJsSha -ne $JsRuntimeExpectedSha) {
    throw "构建门禁失败：app/bin/$JsRuntimeBinName SHA-256 与 portable_build_lock.json 不一致（expected=$JsRuntimeExpectedSha actual=$BinJsSha）。"
}
$BinJsVerRaw = ((& $BinJsPath $JsRuntimeVerArg 2>&1 | Out-String) -split "\r?\n" | Select-Object -First 1).Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($BinJsVerRaw)) {
    throw "构建门禁失败：app/bin/$JsRuntimeBinName 执行 $JsRuntimeVerArg 异常。"
}
$mBinJsVer = [regex]::Match($BinJsVerRaw, '(\d+\.\d+\.\d+)')
if (-not $mBinJsVer.Success) {
    throw "构建门禁失败：无法从 app/bin/$JsRuntimeBinName 输出解析语义版本号（$BinJsVerRaw）。"
}
$BinJsVer = $mBinJsVer.Groups[1].Value
if (-not $AllowCustomJsRuntime -and -not [string]::IsNullOrWhiteSpace($JsRuntimeExpectedVer) -and $BinJsVer -ne $JsRuntimeExpectedVer) {
    throw "构建门禁失败：app/bin/$JsRuntimeBinName 版本不匹配（expected=$JsRuntimeExpectedVer actual=$BinJsVer）。"
}
$EjsCheck = (& $BuiltPyExe -B -c "import yt_dlp_ejs; v = getattr(yt_dlp_ejs, 'version', ''); assert v, 'missing version'; print(v)" 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $EjsCheck -ne [string]$BuildLock.yt_dlp_ejs_version) {
    throw "构建门禁失败：包内 yt_dlp_ejs 版本异常（expected=$($BuildLock.yt_dlp_ejs_version) actual=$EjsCheck）。"
}
$YtDlpVerStr = (& (Join-Path $BinOut "yt-dlp.exe") --version 2>&1 | Select-Object -First 1)

# P0-02: Shared authoritative SQLite FTS5 availability probe (zero double-quote/asterisk PS escaping issues)
$Fts5Check = (& $BuiltPyExe -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from corpus_factory.db import verify_fts5_available; sys.exit(0 if verify_fts5_available() else 1)' $AppOut 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -ne 0) {
    throw "构建门禁失败：包内 Python SQLite FTS5 不可用（$Fts5Check）。"
}

# P3-01: Compute and verify actual assembled SHA-256 of all 3 desktop bridge DLLs before writing manifest
$BridgeDllRel = [ordered]@{
    "Python.Runtime.dll" = "Lib\site-packages\pythonnet\runtime\Python.Runtime.dll"
    "ClrLoader.dll"      = "Lib\site-packages\clr_loader\ffi\dlls\amd64\ClrLoader.dll"
    "WebView2Loader.dll" = "Lib\site-packages\webview\lib\runtimes\win-x64\native\WebView2Loader.dll"
}
$AssembledBridgeHashes = [ordered]@{}
foreach ($kv in $BridgeDllRel.GetEnumerator()) {
    $dllFull = Join-Path $PyOut $kv.Value
    if (-not (Test-Path -LiteralPath $dllFull -PathType Leaf)) {
        throw "构建门禁失败：缺少桌面桥接组件 $($kv.Key)：$dllFull"
    }
    $actualDllSha = (Get-FileHash -LiteralPath $dllFull -Algorithm SHA256).Hash.ToLowerInvariant()
    $expectedDllSha = [string]($BuildLock.desktop_bridge_sha256.$($kv.Key))
    if ([string]::IsNullOrWhiteSpace($expectedDllSha) -or $actualDllSha -ne $expectedDllSha.ToLowerInvariant()) {
        throw "构建门禁失败：桥接组件 $($kv.Key) SHA-256 不匹配！expected=$expectedDllSha actual=$actualDllSha"
    }
    $AssembledBridgeHashes[$kv.Key] = $actualDllSha
}

$ManifestObj = [ordered]@{
    app_version = $Version
    lockfile_sha256 = $LockSha256
    python_version = $PyVerStr
    webview2_min_version = [string]$BuildLock.webview2_min_version
    desktop_bridge_sha256 = $AssembledBridgeHashes
    fts5_enabled = $true
    package_count = $lockedMap.Count
    ffmpeg_version = [string]$BinFfmpeg.VersionLine
    ffmpeg_sha256 = [string]$BinFfmpeg.Sha256
    ffmpeg_configuration = [string]$BinFfmpeg.ConfigLine
    ffprobe_version = [string]$BinFfprobe.VersionLine
    ffprobe_sha256 = [string]$BinFfprobe.Sha256
    ffprobe_configuration = [string]$BinFfprobe.ConfigLine
    yt_dlp_version = [string]$YtDlpVerStr
    yt_dlp_ejs_version = [string]$EjsCheck
    js_runtime_name = $JsRuntimeName
    js_runtime_binary = $JsRuntimeBinName
    js_runtime_version = [string]$BinJsVer
    js_runtime_sha256 = [string]$BinJsSha
    built_at_utc = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
    torch_bundled = $false
    chromium_bundled = $false
    packages = $PkgObj
}
$ManifestJson = $ManifestObj | ConvertTo-Json -Depth 5
[System.IO.File]::WriteAllText((Join-Path $AppOut "BUILD_MANIFEST.json"), $ManifestJson, (New-Object System.Text.UTF8Encoding($false)))

# M3-07: 压缩前再次彻底清理全部 __pycache__ / .pyc / .pyo（杜绝携带构建期绝对路径的字节码入包！）
Get-ChildItem -LiteralPath $AppOut -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
Get-ChildItem -LiteralPath $AppOut -Recurse -File | Where-Object { $_.Extension -in @(".pyc", ".pyo") } | Remove-Item -Force

Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    $StageRoot,
    $TempZipPath,
    [System.IO.Compression.CompressionLevel]::Optimal,
    $true
)

# M3-07: 压缩后内存中逐项扫描 ZIP，严禁出现任何 .pyc/.pyo 或本机构建路径残留！
    # 记录第三方二进制/构建元数据中已知的外部编译路径数量（非本机隐私），严格拦截任何本机用户名或工作区路径！
$zipAuditScript = @"
import os, re, sys, zipfile
zp = sys.argv[1]
bad_pyc = []
bad_local_path = []
bad_secret = []
third_party_build_hits = 0
uname = (os.environ.get('USERNAME') or '').strip().lower()
user_needles = (f'users\\{uname}'.encode('utf-8'), f'users/{uname}'.encode('utf-8')) if len(uname) >= 3 else ()
secret_needles = (b'd2-maison', b'k7-desk')
secret_regexes = (rb'sk-or-v1-[a-z0-9]{20,}', rb'ghp_[a-z0-9]{20,}', rb'github_pat_[a-z0-9_]{20,}')
with zipfile.ZipFile(zp, 'r') as zf:
    for info in zf.infolist():
        nl = info.filename.lower()
        if nl.endswith(('.pyc', '.pyo')) or '/__pycache__/' in nl:
            bad_pyc.append(info.filename)
            continue
        if info.is_dir():
            continue
        blob = zf.read(info.filename)
        bl = blob.lower()
        for needle in (b'.cf_build_', b'word_data', *user_needles):
            if needle in bl:
                bad_local_path.append(info.filename)
                break
        if '/app/python/' not in nl and '/app/bin/' not in nl:
            if any(sn in bl for sn in secret_needles) or any(re.search(rx, bl) for rx in secret_regexes):
                bad_secret.append(info.filename)
        if re.search(rb'[a-z]:[/\\]+users[/\\]+', bl):
            third_party_build_hits += 1
if bad_pyc or bad_local_path or bad_secret:
    print(f'ZIP_LEAK bad_pyc={len(bad_pyc)} bad_path={len(bad_local_path)} bad_secret={len(bad_secret)} sample_pyc={bad_pyc[:3]} sample_path={bad_local_path[:3]} sample_secret={bad_secret[:3]}')
    sys.exit(1)
print(f'ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS third_party_build_refs={third_party_build_hits}')
"@
$zipAuditOut = (& $VenvPy -B -c $zipAuditScript $TempZipPath 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -ne 0) {
    throw "构建安全拦截：便携包存在字节码或本机路径残留！$zipAuditOut"
}
Write-Host "  PASS: $zipAuditOut"

$ZipBytes = (Get-Item -LiteralPath $TempZipPath).Length
$ZipMB = [math]::Round($ZipBytes / 1MB, 2)
if ($ZipMB -gt $MaxZipMB) {
    throw "便携包体积超出硬上限：$ZipMB MB > $MaxZipMB MB（旧发布物保持不变）"
}
$Sha256 = (Get-FileHash -LiteralPath $TempZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
Set-Content -LiteralPath $TempShaPath -Value "$Sha256  $ZipName" -Encoding Ascii

# 仅在新包校验全部通过后才原子替换 dist/ 下最终发布物
Move-Item -LiteralPath $TempZipPath -Destination $ZipPath -Force
Move-Item -LiteralPath $TempShaPath -Destination $ShaPath -Force

Write-Host "============================================================"
Write-Host "BUILD OK: $ZipName"
Write-Host "SIZE    : $ZipMB MB ($ZipBytes bytes)"
Write-Host "SHA-256 : $Sha256"
Write-Host "============================================================"
} finally {
    if (Test-Path -LiteralPath $BuildOwnerMarker -PathType Leaf) {
        $markerVal = (Get-Content -LiteralPath $BuildOwnerMarker -Raw).Trim()
        $workFull = [System.IO.Path]::GetFullPath($BuildWorkDir).TrimEnd('\')
        $distPrefix = [System.IO.Path]::GetFullPath($DistDir).TrimEnd('\') + '\'
        if ($markerVal -eq $BuildGuid -and $workFull.StartsWith($distPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
            Remove-Item -LiteralPath $BuildWorkDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}
