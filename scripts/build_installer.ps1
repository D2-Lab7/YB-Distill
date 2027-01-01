<#
.SYNOPSIS
    构建 YB-Distill Windows 标准向导安装包（Inno Setup 6: setup.exe）。
.DESCRIPTION
    1. 从 app/corpus_factory/__init__.py::__version__ 读取唯一权威版本号；
    2. 校验已发布的便携包 .zip 与 .sha256 严格一致；
    3. 解压至仓库内忽略目录 dist/_build_tmp/，复核 0 .pyc / 0 user_data 文件 /
       BUILD_MANIFEST / 3 桥接 DLL / FFmpeg / FFprobe / 内置 JS Runtime / 57 锁定包 / SQLite FTS5；
    4. 更新适配双形态说明的《首次使用必读（1分钟上手）.txt》（UTF-8 BOM）；
    5. 调用 ISCC.exe 编译 scripts/installer.iss 生成单文件 setup.exe 与配套 .sha256。
#>

[CmdletBinding()]
param(
    [string]$ZipPath = "",
    [string]$IsccPath = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$InitPyPath = Join-Path $RepoRoot "app\corpus_factory\__init__.py"
$InitContent = Get-Content -LiteralPath $InitPyPath -Raw -Encoding UTF8
$mVer = [regex]::Match($InitContent, '__version__\s*=\s*"([^"]+)"')
if (-not $mVer.Success) {
    throw "无法从 app/corpus_factory/__init__.py 读取 __version__。"
}
$Version = $mVer.Groups[1].Value

$DistDir = Join-Path $RepoRoot "dist"
$BuildTmpRoot = Join-Path $DistDir "_build_tmp"
New-Item -ItemType Directory -Path $BuildTmpRoot -Force | Out-Null

$OrigTemp = $env:TEMP
$OrigTmp = $env:TMP
$env:TEMP = $BuildTmpRoot
$env:TMP = $BuildTmpRoot

$RunGuid = [Guid]::NewGuid().ToString("N").Substring(0, 12)
$StageParent = Join-Path $BuildTmpRoot "installer_stage_$RunGuid"
$StageRoot = Join-Path $StageParent "YB-Distill"

try {
    if ([string]::IsNullOrWhiteSpace($ZipPath)) {
        $ZipPath = Join-Path $DistDir "YB-Distill-v$Version-win64-portable.zip"
    }
    if (-not (Test-Path -LiteralPath $ZipPath -PathType Leaf)) {
        throw "未找到便携压缩包：$ZipPath"
    }
    $ShaFile = "$ZipPath.sha256"
    if (-not (Test-Path -LiteralPath $ShaFile -PathType Leaf)) {
        throw "未找到便携包 SHA-256 校验文件：$ShaFile"
    }
    $ExpectedZipSha = ((Get-Content -LiteralPath $ShaFile -Raw).Trim() -split "\s+")[0].ToLowerInvariant()
    $ActualZipSha = (Get-FileHash -LiteralPath $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ActualZipSha -ne $ExpectedZipSha) {
        throw "便携包 SHA-256 校验不一致！expected=$ExpectedZipSha actual=$ActualZipSha"
    }
    Write-Host "[1/5] 已校验便携包 SHA-256：$ActualZipSha"

    # 定位 Inno Setup 6 编译器 ISCC.exe
    $ResolvedIscc = ""
    if (-not [string]::IsNullOrWhiteSpace($IsccPath)) {
        $ResolvedIscc = $IsccPath
    } elseif (-not [string]::IsNullOrWhiteSpace($env:YB_INNO_ISCC)) {
        $ResolvedIscc = $env:YB_INNO_ISCC
    } else {
        $ResolvedIscc = Join-Path $RepoRoot ".tools\InnoSetup6\ISCC.exe"
    }
    if (-not (Test-Path -LiteralPath $ResolvedIscc -PathType Leaf)) {
        throw "未找到 Inno Setup 6 编译器 ISCC.exe：$ResolvedIscc"
    }
    Write-Host "[2/5] 已定位编译器：$ResolvedIscc"

    # 解压至临时干净组装目录
    New-Item -ItemType Directory -Path $StageParent -Force | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $StageParent)
    if (-not (Test-Path -LiteralPath (Join-Path $StageRoot "YB-Distill.exe") -PathType Leaf)) {
        throw "便携包解压结构异常，缺少 YB-Distill.exe：$StageRoot"
    }

    # 校验 0 .pyc/.pyo/__pycache__ 与 0 user_data 文件
    $AppDir = Join-Path $StageRoot "app"
    $PycItems = @(Get-ChildItem -LiteralPath $AppDir -Recurse -Force | Where-Object {
        ($_.PSIsContainer -and $_.Name -eq "__pycache__") -or (-not $_.PSIsContainer -and $_.Extension -in @(".pyc", ".pyo"))
    })
    if ($PycItems.Count -gt 0) {
        throw "解压源 app/ 中检测到字节码残留（count=$($PycItems.Count)）。"
    }

    $StageUserData = Join-Path $StageRoot "user_data"
    if (Test-Path -LiteralPath $StageUserData -PathType Container) {
        $UdFiles = @(Get-ChildItem -LiteralPath $StageUserData -Recurse -Force -File)
        if ($UdFiles.Count -gt 0) {
            throw "便携包解压源 user_data/ 非空（files=$($UdFiles.Count)），拒绝封装。"
        }
        Remove-Item -LiteralPath $StageUserData -Recurse -Force
    }

    # 复核 BUILD_MANIFEST、锁定依赖（57 包）、桥接 DLL、媒体二进制、JS Runtime 与 SQLite FTS5
    $LockPath = Join-Path $PSScriptRoot "portable_build_lock.json"
    $ManifestPath = Join-Path $AppDir "BUILD_MANIFEST.json"
    if (-not (Test-Path -LiteralPath $LockPath -PathType Leaf)) {
        throw "缺少版本锁定清单：$LockPath"
    }
    if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
        throw "解压源缺少 app/BUILD_MANIFEST.json。"
    }
    $BuildLock = Get-Content -LiteralPath $LockPath -Raw | ConvertFrom-Json
    $Manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
    if ([string]$Manifest.app_version -ne $Version) {
        throw "BUILD_MANIFEST 版本与 __version__ 不一致：manifest=$($Manifest.app_version) init=$Version"
    }

    $BridgeRelMap = [ordered]@{
        "Python.Runtime.dll" = "python\Lib\site-packages\pythonnet\runtime\Python.Runtime.dll"
        "ClrLoader.dll"      = "python\Lib\site-packages\clr_loader\ffi\dlls\amd64\ClrLoader.dll"
        "WebView2Loader.dll" = "python\Lib\site-packages\webview\lib\runtimes\win-x64\native\WebView2Loader.dll"
    }
    foreach ($kv in $BridgeRelMap.GetEnumerator()) {
        $fp = Join-Path $AppDir $kv.Value
        if (-not (Test-Path -LiteralPath $fp -PathType Leaf)) {
            throw "缺少桌面桥接组件 $($kv.Key)：$fp"
        }
        $act = (Get-FileHash -LiteralPath $fp -Algorithm SHA256).Hash.ToLowerInvariant()
        $expLock = ([string]$BuildLock.desktop_bridge_sha256.$($kv.Key)).ToLowerInvariant()
        $expMan = ([string]$Manifest.desktop_bridge_sha256.$($kv.Key)).ToLowerInvariant()
        if ($act -ne $expLock -or $act -ne $expMan) {
            throw "桥接组件 $($kv.Key) SHA-256 校验失败：actual=$act lock=$expLock manifest=$expMan"
        }
    }

    $FfmpegSha = (Get-FileHash -LiteralPath (Join-Path $AppDir "bin\ffmpeg.exe") -Algorithm SHA256).Hash.ToLowerInvariant()
    $FfprobeSha = (Get-FileHash -LiteralPath (Join-Path $AppDir "bin\ffprobe.exe") -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($FfmpegSha -ne ([string]$BuildLock.ffmpeg_sha256).ToLowerInvariant() -or $FfmpegSha -ne ([string]$Manifest.ffmpeg_sha256).ToLowerInvariant()) {
        throw "ffmpeg.exe SHA-256 与锁定清单/BUILD_MANIFEST 不一致。"
    }
    if ($FfprobeSha -ne ([string]$BuildLock.ffprobe_sha256).ToLowerInvariant() -or $FfprobeSha -ne ([string]$Manifest.ffprobe_sha256).ToLowerInvariant()) {
        throw "ffprobe.exe SHA-256 与锁定清单/BUILD_MANIFEST 不一致。"
    }
    $JsBinName = [string]$BuildLock.js_runtime_binary
    $JsBinPath = Join-Path $AppDir "bin\$JsBinName"
    if (-not (Test-Path -LiteralPath $JsBinPath -PathType Leaf)) {
        throw "缺少内置 JS Runtime：$JsBinPath"
    }
    $JsBinSha = (Get-FileHash -LiteralPath $JsBinPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($JsBinSha -ne ([string]$BuildLock.js_runtime_sha256).ToLowerInvariant() -or $JsBinSha -ne ([string]$Manifest.js_runtime_sha256).ToLowerInvariant()) {
        throw "$JsBinName SHA-256 与锁定清单/BUILD_MANIFEST 不一致。"
    }
    $LockSha = (Get-FileHash -LiteralPath $LockPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ([string]$Manifest.lockfile_sha256 -ne $LockSha) {
        throw "BUILD_MANIFEST lockfile_sha256 与当前 portable_build_lock.json 不一致。"
    }
    if ([string]$Manifest.js_runtime_version -ne [string]$BuildLock.js_runtime_version) {
        throw "BUILD_MANIFEST js_runtime_version 与锁定清单不一致（manifest=$($Manifest.js_runtime_version) lock=$($BuildLock.js_runtime_version)）。"
    }
    if ([string]$Manifest.yt_dlp_ejs_version -ne [string]$BuildLock.yt_dlp_ejs_version) {
        throw "BUILD_MANIFEST yt_dlp_ejs_version 与锁定清单不一致（manifest=$($Manifest.yt_dlp_ejs_version) lock=$($BuildLock.yt_dlp_ejs_version)）。"
    }
    if ([string]$BuildLock.js_runtime_name -eq "deno") {
        $DenoLicPath = Join-Path $AppDir "licenses\DENO_LICENSE.txt"
        if (-not (Test-Path -LiteralPath $DenoLicPath -PathType Leaf)) {
            throw "缺少随包 Deno MIT 许可文本：$DenoLicPath"
        }
        $DenoLicSha = (Get-FileHash -LiteralPath $DenoLicPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($DenoLicSha -ne ([string]$BuildLock.js_runtime_license_sha256).ToLowerInvariant()) {
            throw "随包 DENO_LICENSE.txt SHA-256 校验失败。"
        }
    }

    $PyExe = Join-Path $AppDir "python\python.exe"
    $PkgJson = (& $PyExe -B -c "import importlib.metadata as m, json; pkgs = sorted(((d.metadata.get('Name') or '').strip(), d.version) for d in m.distributions() if (d.metadata.get('Name') or '').strip()); print(json.dumps({k: v for k, v in pkgs}, sort_keys=True))" | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "读取包内 Python 依赖清单失败。"
    }
    $PkgObj = $PkgJson | ConvertFrom-Json
    $ActualPkgs = @{}
    foreach ($p in $PkgObj.PSObject.Properties) { $ActualPkgs[$p.Name] = [string]$p.Value }
    $LockedPkgs = @{}
    foreach ($p in $BuildLock.packages.PSObject.Properties) { $LockedPkgs[$p.Name] = [string]$p.Value }
    $Diffs = New-Object System.Collections.Generic.List[string]
    foreach ($k in $LockedPkgs.Keys) {
        if (-not $ActualPkgs.ContainsKey($k)) { $Diffs.Add("missing:$k") }
        elseif ($ActualPkgs[$k] -ne $LockedPkgs[$k]) { $Diffs.Add("drift:$k") }
    }
    foreach ($k in $ActualPkgs.Keys) {
        if (-not $LockedPkgs.ContainsKey($k)) { $Diffs.Add("extra:$k") }
    }
    if ($Diffs.Count -gt 0) {
        throw "依赖锁定校验失败：$($Diffs -join ', ')"
    }

    $FtsOut = (& $PyExe -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from corpus_factory.db import verify_fts5_available; sys.exit(0 if verify_fts5_available() else 1)' $AppDir 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "包内 Python SQLite FTS5 不可用：$FtsOut"
    }
    Write-Host "[3/5] 组装源零污染与依赖完整性复核通过（$($LockedPkgs.Count) 个锁定包、3 桥接 DLL、FFmpeg/FFprobe、$JsBinName、FTS5）"

    # 写入适配双形态（标准安装版 setup.exe / 免安装便携版 portable.zip）的新手必读说明
    $FirstReadTxt = @"
YB-Distill（元宝视频知识蒸馏工坊 · D² Lab 出品 · v$Version）
首次使用必读（1 分钟上手）
============================================================

1. 选择适合你的版本形态
   - 标准向导安装版（YB-Distill-v$Version-win64-setup.exe，推荐大多数用户）：
     双击运行安装向导，可自由选择安装目录（支持中文和空格路径，无需管理员权限），
     自动创建桌面与开始菜单快捷方式，并支持系统「已安装的应用」标准卸载。
   - 免安装绿色便携版（YB-Distill-v$Version-win64-portable.zip）：
     右键「全部解压缩」到普通文件夹后双击 YB-Distill.exe 即可使用，适合移动硬盘或多实例场景。
     请勿直接在压缩包预览窗口里双击运行，否则无法保存知识库与设置。

   启动后将直接打开独立的 Windows 桌面程序窗口（基于 pywebview + WebView2，
   不再跳转到浏览器标签页；Windows 10/11 系统默认已内置 WebView2 运行环境）。

2. 第一次打开弹出蓝底保护提示怎么办？
   个人开源工具没有购买商业签名证书，Windows 可能会弹出「Windows 已保护你的电脑」。
   点左上角「更多信息」-> 再点下方「仍要运行」就能正常打开（也可以用配套 .sha256 核对文件完整性）。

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

4. 覆盖升级与安全卸载（严防丢库）
   - 标准安装版升级：升级前请先完全退出正在运行的 YB-Distill，再运行新版 setup.exe 覆盖安装到同一目录，
     安装器会自动保留 user_data 文件夹中的全部配置、采集记录与知识库。
   - 标准安装版卸载：从系统「已安装的应用」或安装目录内的 unins000.exe 启动卸载，
     卸载时会弹出提示询问是否保留 user_data 文件夹（默认选项为「是 = 保留数据」）；
     选择「否」才会清除安装目录下的 user_data（外部自定义知识库目录不受影响）。
   - 免安装便携版升级：先彻底退出旧版，仅将新压缩包里的 YB-Distill.exe 与 app 覆盖到原目录，
     务必保留原 user_data 文件夹不动。新版首次启动会自动备份旧库（user_data/backups/state_pre_v110_*.db）并无损迁移。

5. 内置 11 套深加工预置专题
   涵盖通用干货与随手收藏、编程开发与 AI 工程、金融投研、电商营销、软件 UI 拆解、数码硬件、职场效率、
   备考外语、美食菜谱、健身康复、人文播客；可在「专题管理」中自由重命名、置顶排序、隐藏/显示或安全删除。

6. 小贴士
   - 软件完全在你电脑本地运行，没有任何后台遥测统计上报。
   - 更多常见问题请打开软件后点击右上角「使用手册」。
"@
    [System.IO.File]::WriteAllText(
        (Join-Path $StageRoot "首次使用必读（1分钟上手）.txt"),
        $FirstReadTxt,
        (New-Object System.Text.UTF8Encoding($true))
    )

    # 调用 ISCC.exe 编译安装脚本
    $IssPath = Join-Path $PSScriptRoot "installer.iss"
    $IconPath = Join-Path $RepoRoot "app\assets\yb_distill.ico"
    $LicensePath = Join-Path $RepoRoot "LICENSE"
    $OutputExeName = "YB-Distill-v$Version-win64-setup.exe"
    $OutputExePath = Join-Path $DistDir $OutputExeName
    $OutputShaPath = "$OutputExePath.sha256"

    if (-not (Test-Path -LiteralPath $IssPath -PathType Leaf)) { throw "缺少安装脚本：$IssPath" }
    if (-not (Test-Path -LiteralPath $IconPath -PathType Leaf)) { throw "缺少应用图标：$IconPath" }
    if (-not (Test-Path -LiteralPath $LicensePath -PathType Leaf)) { throw "缺少许可文件：$LicensePath" }

    Write-Host "[4/5] 正在调用 ISCC.exe 编译 $OutputExeName ..."
    $isccArgs = @(
        "/DMyAppVersion=$Version",
        "/DSourceDir=$StageRoot",
        "/DOutputDir=$DistDir",
        "/DIconFile=$IconPath",
        "/DLicenseFile=$LicensePath",
        $IssPath
    )
    & $ResolvedIscc @isccArgs
    if ($LASTEXITCODE -ne 0) {
        throw "ISCC.exe 编译失败（ExitCode=$LASTEXITCODE）。"
    }

    if (-not (Test-Path -LiteralPath $OutputExePath -PathType Leaf)) {
        throw "未生成目标安装包：$OutputExePath"
    }

    # 验证 PE 头（MZ + PE\0\0）与体积硬上限 < 500 MB
    $item = Get-Item -LiteralPath $OutputExePath
    $MaxBytes = 500 * 1024 * 1024
    if ($item.Length -le 0 -or $item.Length -ge $MaxBytes) {
        throw "安装包体积超出允许范围（0 < size < 500 MB）：$($item.Length) bytes"
    }
    $fs = [System.IO.File]::OpenRead($OutputExePath)
    try {
        $br = New-Object System.IO.BinaryReader($fs)
        $mz = $br.ReadUInt16()
        if ($mz -ne 0x5A4D) {
            throw "安装包 PE DOS 头校验失败（expected 0x5A4D）。"
        }
        $fs.Seek(0x3C, [System.IO.SeekOrigin]::Begin) | Out-Null
        $peOffset = $br.ReadInt32()
        $fs.Seek($peOffset, [System.IO.SeekOrigin]::Begin) | Out-Null
        $peSig = $br.ReadUInt32()
        if ($peSig -ne 0x00004550) {
            throw "安装包 PE 签名校验失败（expected 0x00004550）。"
        }
    } finally {
        $fs.Dispose()
    }

    # 生成与 portable.zip.sha256 同格式的配套校验文件
    $SetupSha = (Get-FileHash -LiteralPath $OutputExePath -Algorithm SHA256).Hash.ToLowerInvariant()
    $ShaContent = "$SetupSha  $OutputExeName`n"
    [System.IO.File]::WriteAllText($OutputShaPath, $ShaContent, (New-Object System.Text.UTF8Encoding($false)))

    $SizeMb = [Math]::Round($item.Length / 1MB, 2)
    Write-Host "[5/5] BUILD_INSTALLER_OK"
    Write-Host "  File   : $OutputExePath"
    Write-Host "  Size   : $($item.Length) bytes ($SizeMb MB)"
    Write-Host "  SHA256 : $SetupSha"
    Write-Host "  Sidecar: $OutputShaPath"
} finally {
    if (Test-Path -LiteralPath $StageParent) {
        Remove-Item -LiteralPath $StageParent -Recurse -Force -ErrorAction SilentlyContinue
    }
    $env:TEMP = $OrigTemp
    $env:TMP = $OrigTmp
}
