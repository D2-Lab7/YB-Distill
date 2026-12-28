<#
.SYNOPSIS
    构建 YB-Distill v1.0.0 免安装 Windows x64 便携版（输出至 ./dist/，不入 Git 仓）。
.DESCRIPTION
    - 严禁依赖本机硬编码路径，自动解析 Python、FFmpeg、csc.exe。
    - 零 PyTorch 依赖，不捆绑 Chromium（复用本机 Edge/Chrome），压缩包体积目标 < 500 MB。
    - 生成 YB-Distill-v1.0.0-win64-portable.zip 与 .sha256 校验文件。
#>

[CmdletBinding()]
param(
    [string]$Version = "1.0.0",
    [string]$FfmpegDir = "",
    [int]$MaxZipMB = 500,
    [switch]$AllowCustomFfmpeg
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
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
YB-Distill（元宝视频知识蒸馏工坊 · D² Lab 出品）
首次使用必读（1 分钟上手）
============================================================

1. 先完整解压到普通文件夹，再双击 YB-Distill.exe
   不要直接在压缩包预览窗口里双击运行，否则无法保存你的知识库和设置。
   （支持中文和空格路径，例如 <你的盘符>/我的工具/YB-Distill/）

2. 第一次打开弹出蓝底保护提示怎么办？
   个人开源工具没有购买商业签名证书，Windows 可能会弹出「Windows 已保护你的电脑」。
   点左上角「更多信息」→ 再点下方「仍要运行」就能正常打开（也可以用配套 .sha256 核对压缩包完整性）。

3. 4 步零障碍上手流程
   (1) 确认存储与代理：首次弹窗或「设置 -> 网络代理」可点「一键读取本机代理」
       （代理仅用于 YouTube 和外网 AI，抖音默认走本地直连，不受影响）。
   (2) 采集素材：抖音单条视频免登录可直接抓；批量抓博主主页建议点顶栏「抖音」胶囊扫码登录。
       YouTube 公开视频配合代理免登即可抓取；仅在遇到人机校验时点顶栏「YouTube」胶囊导入 cookies.txt。
   (3) 知识蒸馏：
       - 免 API（零接口费）：生成的指令包含本地路径与完整专题规则，需粘给支持读写本地文件的 AI Agent
         （如 Antigravity、Codex、Cursor / Trae、Gemini 桌面端 / CLI、豆包电脑版工作模式、通义千问桌面 Agent）；
         只用网页版聊天的话，可去「3. 知识库与投喂导出」复制初稿文本直接发给 AI。
       - API 自动蒸馏：在「设置 -> API 模型配置」填好 Key 并点击「测试连接」，即可软件内一键出稿。
   (4) 阅览与导出：自己看点「导出带图 Word (.docx)」；喂大模型可选「精简规则包」或「完整资料包」导出 (.md)。

4. 内置 11 套深加工预置专题
   涵盖通用干货与随手收藏、编程开发与 AI 工程、金融投研、电商营销、软件 UI 拆解、数码硬件、职场效率、
   备考外语、美食菜谱、健身康复、人文播客；可在「专题管理」中自由重命名、置顶排序、隐藏/显示或安全删除。

5. 以后出新版本怎么升级不丢数据？
   先关掉正在运行的软件，把新版本压缩包里的 app 文件夹（顺手把新版 YB-Distill.exe 也替换掉）覆盖到你原来的文件夹里。
   千万不要删除 user_data 文件夹——你的设置、采集记录、原视频和攒下来的知识库全在里面，升级完 100% 保留。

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

Write-Host "[4/6] 打包 ffmpeg/ffprobe 与相对路径 yt-dlp.exe 转发器..."
Copy-Item -LiteralPath $FfmpegExe -Destination (Join-Path $BinOut "ffmpeg.exe") -Force
Copy-Item -LiteralPath $FfprobeExe -Destination (Join-Path $BinOut "ffprobe.exe") -Force

$TempBuildDir = Join-Path ([System.IO.Path]::GetTempPath()) ("cf_build_" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Path $TempBuildDir -Force | Out-Null
try {
    $YtShimCs = Join-Path $TempBuildDir "yt_dlp_shim.cs"
    @'
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Threading;

[assembly: AssemblyTitle("yt-dlp portable shim")]
[assembly: AssemblyCompany("D² Lab")]
[assembly: AssemblyProduct("YB-Distill")]
[assembly: AssemblyCopyright("Copyright (c) 2026-present D² Lab")]
[assembly: AssemblyVersion("1.0.0.0")]

internal static class YtDlpShim
{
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

    private static void PumpStream(Stream src, Stream dst)
    {
        try
        {
            byte[] buf = new byte[8192];
            int n;
            while ((n = src.Read(buf, 0, buf.Length)) > 0)
            {
                dst.Write(buf, 0, n);
                dst.Flush();
            }
        }
        catch (Exception)
        {
            // Parent pipe closed early or process terminated.
        }
    }

    private static int Main(string[] args)
    {
        string binDir = AppDomain.CurrentDomain.BaseDirectory;
        string appDir = Path.GetFullPath(Path.Combine(binDir, ".."));
        string pyExe = Path.Combine(appDir, "python", "python.exe");
        if (!File.Exists(pyExe))
        {
            Console.Error.WriteLine("[yt-dlp shim] Embedded python not found: " + pyExe);
            return 127;
        }
        var argBuf = new StringBuilder("-B -m yt_dlp");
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
        using (var proc = Process.Start(psi))
        {
            if (proc == null)
            {
                Console.Error.WriteLine("[yt-dlp shim] Failed to start embedded python process.");
                return 1;
            }
            Stream outDst = Console.OpenStandardOutput();
            Stream errDst = Console.OpenStandardError();
            var tOut = new Thread(() => PumpStream(proc.StandardOutput.BaseStream, outDst)) { IsBackground = true };
            var tErr = new Thread(() => PumpStream(proc.StandardError.BaseStream, errDst)) { IsBackground = true };
            tOut.Start();
            tErr.Start();
            proc.WaitForExit();
            tOut.Join(3000);
            tErr.Join(3000);
            return proc.ExitCode;
        }
    }
}
'@ | Set-Content -LiteralPath $YtShimCs -Encoding UTF8

    $YtExeOut = Join-Path $BinOut "yt-dlp.exe"
    & $CscExe /nologo /optimize+ /target:exe /platform:x64 "/out:$YtExeOut" $YtShimCs
    if ($LASTEXITCODE -ne 0) {
        throw "编译 yt-dlp.exe 转发器失败（ExitCode=$LASTEXITCODE）。"
    }

    Write-Host "[5/6] 编译无黑框 GUI 启动器 YB-Distill.exe（含元宝多分辨率图标与版本信息）..."
    $LauncherCs = Join-Path $TempBuildDir "launcher.cs"
    @'
using System;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

[assembly: AssemblyTitle("YB-Distill")]
[assembly: AssemblyDescription("Local-first video knowledge distillation workbench by D² Lab")]
[assembly: AssemblyCompany("D² Lab")]
[assembly: AssemblyProduct("YB-Distill")]
[assembly: AssemblyCopyright("Copyright (c) 2026-present D² Lab")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

internal static class YBDistillLauncher
{
    private static readonly Regex ArchiveTempRegex = new Regex(
        @"[\\/]temp[\\/](?:rar\$|7z|wz)[a-z0-9._-]*|\.zip[\\/]|[\\/]inetcache[\\/]",
        RegexOptions.IgnoreCase | RegexOptions.Compiled
    );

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
        string headless = Environment.GetEnvironmentVariable("CF_HEADLESS_LAUNCHER");
        if (headless == "1")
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

    private static bool CheckHealth(string baseUrl)
    {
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
                return resp.StatusCode == HttpStatusCode.OK && body.Contains("yb-distill");
            }
        }
        catch
        {
            return false;
        }
    }

    private static string ReadInstanceUrl(string instanceFile)
    {
        try
        {
            if (!File.Exists(instanceFile)) return "";
            string text = File.ReadAllText(instanceFile, Encoding.UTF8);
            var m = Regex.Match(text, "\"url\"\\s*:\\s*\"([^\"]+)\"");
            return m.Success ? m.Groups[1].Value : "";
        }
        catch
        {
            return "";
        }
    }

    private static void OpenConsoleUrl(string url)
    {
        if (Environment.GetEnvironmentVariable("CF_NO_BROWSER") == "1") return;
        try
        {
            Process.Start(new ProcessStartInfo { FileName = url, UseShellExecute = true });
        }
        catch (Exception ex)
        {
            Log("打开浏览器失败：" + ex.Message);
        }
    }

    private static string ComputeMutexSuffix(string baseDir)
    {
        using (var sha = SHA256.Create())
        {
            byte[] hash = sha.ComputeHash(Encoding.UTF8.GetBytes(Path.GetFullPath(baseDir).TrimEnd('\\').ToLowerInvariant()));
            var sb = new StringBuilder();
            for (int i = 0; i < 8; i++) sb.Append(hash[i].ToString("x2"));
            return sb.ToString();
        }
    }

    [STAThread]
    private static int Main()
    {
        string baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        string userDataDir = Path.Combine(baseDir, "user_data");
        string logsDir = Path.Combine(userDataDir, "logs");
        string instanceFile = Path.Combine(userDataDir, "tmp", "server_instance.json");
        LogPath = Path.Combine(logsDir, "launcher.log");

        // 1. 压缩包临时目录拦截
        if (ArchiveTempRegex.IsMatch(baseDir))
        {
            ShowGuide(
                "检测到您正在压缩包临时目录内直接双击运行 YB-Distill。\n\n"
                + "请先将压缩包完整解压到一个独立的普通文件夹（例如文档或数据盘目录），再双击 YB-Distill.exe 启动。",
                true
            );
            return 2;
        }

        // 2. 写权限校验
        try
        {
            Directory.CreateDirectory(logsDir);
            string probe = Path.Combine(userDataDir, ".write_probe_" + Process.GetCurrentProcess().Id);
            File.WriteAllText(probe, "ok", Encoding.UTF8);
            File.Delete(probe);
        }
        catch (Exception ex)
        {
            ShowGuide(
                "当前目录没有写入权限，无法保存配置与知识库数据：\n" + baseDir
                + "\n\n错误：" + ex.Message
                + "\n请将整个 YB-Distill 文件夹移动到普通用户可写目录后再启动。",
                true
            );
            return 2;
        }

        // 3. 单实例防多开：已有实例在线则直接唤醒浏览器并退出
        string existingUrl = ReadInstanceUrl(instanceFile);
        if (!string.IsNullOrEmpty(existingUrl) && CheckHealth(existingUrl))
        {
            Log("检测到已有运行中实例，直接唤醒控制台：" + existingUrl);
            OpenConsoleUrl(existingUrl);
            return 0;
        }

        bool createdNew = false;
        string mutexName = "Local\\YBDistill_" + ComputeMutexSuffix(baseDir);
        using (var mutex = new Mutex(true, mutexName, out createdNew))
        {
            if (!createdNew)
            {
                // 等待正在启动的首实例写入健康地址
                for (int i = 0; i < 40; i++)
                {
                    existingUrl = ReadInstanceUrl(instanceFile);
                    if (!string.IsNullOrEmpty(existingUrl) && CheckHealth(existingUrl))
                    {
                        Log("唤醒启动中实例：" + existingUrl);
                        OpenConsoleUrl(existingUrl);
                        return 0;
                    }
                    Thread.Sleep(250);
                }
            }

            string pyDir = Path.Combine(baseDir, "app", "python");
            string pywExe = Path.Combine(pyDir, "pythonw.exe");
            string pyExe = File.Exists(pywExe) ? pywExe : Path.Combine(pyDir, "python.exe");
            if (!File.Exists(pyExe))
            {
                string msg = "缺少内置运行时：" + pyExe + "\n请确认已完整解压整个便携包，且未被杀毒软件误删文件。";
                Log(msg);
                ShowGuide(msg, true);
                return 3;
            }

            string appDir = Path.Combine(baseDir, "app");
            string binDir = Path.Combine(appDir, "bin");
            var psi = new ProcessStartInfo
            {
                FileName = pyExe,
                Arguments = "-m corpus_factory.server",
                WorkingDirectory = baseDir,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = false,
                RedirectStandardError = false
            };
            psi.EnvironmentVariables["CF_NO_BROWSER"] = "1";
            psi.EnvironmentVariables["CF_REDIRECT_STDIO_TO_LOG"] = "1";
            psi.EnvironmentVariables["CF_USER_DATA_DIR"] = userDataDir;
            psi.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            string origPath = psi.EnvironmentVariables["PATH"] ?? "";
            psi.EnvironmentVariables["PATH"] = binDir + ";" + origPath;

            Log("正在拉起后台服务：" + pyExe + " -m corpus_factory.server");
            Process proc;
            try
            {
                proc = new Process { StartInfo = psi, EnableRaisingEvents = true };
                proc.Start();
            }
            catch (Exception ex)
            {
                string msg = "启动后台服务失败：" + ex.Message;
                Log(msg);
                ShowGuide(msg, true);
                return 4;
            }

            // 等待健康检查就绪（最长 25s）
            for (int i = 0; i < 100; i++)
            {
                if (proc.HasExited)
                {
                    string msg = "后台服务异常提前退出（ExitCode=" + proc.ExitCode + "），请查看日志：\n" + LogPath;
                    Log(msg);
                    ShowGuide(msg, true);
                    return 5;
                }
                string readyUrl = ReadInstanceUrl(instanceFile);
                if (!string.IsNullOrEmpty(readyUrl) && CheckHealth(readyUrl))
                {
                    Log("后台服务就绪（pid=" + proc.Id + "）：" + readyUrl);
                    OpenConsoleUrl(readyUrl);
                    return 0;
                }
                Thread.Sleep(250);
            }

            string timeoutMsg = "后台服务启动超时，请查看日志：" + LogPath;
            Log(timeoutMsg);
            ShowGuide(timeoutMsg, true);
            return 6;
        }
    }
}
'@ | Set-Content -LiteralPath $LauncherCs -Encoding UTF8

    $LauncherOut = Join-Path $StageRoot "YB-Distill.exe"
    & $CscExe /nologo /optimize+ /target:winexe /platform:x64 "/win32icon:$IconPath" "/out:$LauncherOut" /r:System.Windows.Forms.dll $LauncherCs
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
$YtDlpVerStr = (& (Join-Path $BinOut "yt-dlp.exe") --version 2>&1 | Select-Object -First 1)
$ManifestObj = [ordered]@{
    app_version = $Version
    lockfile_sha256 = $LockSha256
    python_version = $PyVerStr
    ffmpeg_version = [string]$BinFfmpeg.VersionLine
    ffmpeg_sha256 = [string]$BinFfmpeg.Sha256
    ffmpeg_configuration = [string]$BinFfmpeg.ConfigLine
    ffprobe_version = [string]$BinFfprobe.VersionLine
    ffprobe_sha256 = [string]$BinFfprobe.Sha256
    ffprobe_configuration = [string]$BinFfprobe.ConfigLine
    yt_dlp_version = [string]$YtDlpVerStr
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
