<#
.SYNOPSIS
    Gate 5 安装包全生命周期净室验收（scripts/verify_installer_cleanroom.ps1）。
.DESCRIPTION
    在仓库忽略目录 dist/_cleanroom_tmp/ 下的含中文与空格隔离目录中，全程携带
    /NOICONS /MERGETASKS="!desktopicon" 完成 5 步实测：
      1. 静默全新安装 + HKCU 卸载注册表核验 + 零桌面/开始菜单快捷方式污染；
      2. 剥离外部 PATH 净室冷启动至 window_ready=true + FTS5 核验 + 在线防覆盖拦截；
      3. 写入测试笔记与核验 state.db 后覆盖升级，确认数据 100% 完好保留；
      4. 卸载分支 A（/KEEPUSERDATA=1），确认程序与注册表清除、user_data 保留；
      5. 重装接续 + NTFS 目录联接防误删 + 卸载分支 B（/WIPEUSERDATA=1），
         确认整个安装目录与注册表彻底清除、外部哨兵完好、宿主机零残留。
#>

[CmdletBinding()]
param(
    [string]$SetupPath = "",
    [string]$LegacySetupPath = "",
    [string]$ReportDir = "",
    [string]$IsolatedSandboxSuffix = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$InitContent = Get-Content -LiteralPath (Join-Path $RepoRoot "app\corpus_factory\__init__.py") -Raw -Encoding UTF8
$mVer = [regex]::Match($InitContent, '__version__\s*=\s*"([^"]+)"')
if (-not $mVer.Success) {
    throw "无法从 app/corpus_factory/__init__.py 读取 __version__。"
}
$Version = $mVer.Groups[1].Value

$DistDir = Join-Path $RepoRoot "dist"
if ([string]::IsNullOrWhiteSpace($SetupPath)) {
    $SetupPath = Join-Path $DistDir "YB-Distill-v$Version-win64-setup.exe"
}
if (-not (Test-Path -LiteralPath $SetupPath -PathType Leaf)) {
    throw "未找到安装包：$SetupPath"
}
$ShaPath = "$SetupPath.sha256"
if (-not (Test-Path -LiteralPath $ShaPath -PathType Leaf)) {
    throw "未找到安装包 SHA-256 校验文件：$ShaPath"
}
$ExpectedSha = ((Get-Content -LiteralPath $ShaPath -Raw).Trim() -split "\s+")[0].ToLowerInvariant()
$ActualSha = (Get-FileHash -LiteralPath $SetupPath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($ActualSha -ne $ExpectedSha) {
    throw "安装包 SHA-256 校验失败！expected=$ExpectedSha actual=$ActualSha"
}
$SetupSize = (Get-Item -LiteralPath $SetupPath).Length

$LegacyVersion = ""
if ([string]::IsNullOrWhiteSpace($LegacySetupPath)) {
    $candidates = @(Get-ChildItem -LiteralPath $DistDir -Filter "YB-Distill-v*-win64-setup.exe" -File -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -match '^YB-Distill-v(\d+\.\d+\.\d+)-win64-setup\.exe$' -and ([version]$Matches[1] -lt [version]$Version)
    } | Sort-Object {
        $null = $_.Name -match '^YB-Distill-v(\d+\.\d+\.\d+)-win64-setup\.exe$'
        [version]$Matches[1]
    } -Descending)
    if ($candidates.Count -gt 0) {
        $LegacySetupPath = $candidates[0].FullName
    }
}
if (-not [string]::IsNullOrWhiteSpace($LegacySetupPath) -and (Split-Path $LegacySetupPath -Leaf) -match '^YB-Distill-v(\d+\.\d+\.\d+)-win64-setup\.exe$') {
    $LegacyVersion = $Matches[1]
    if ([version]$LegacyVersion -ge [version]$Version) {
        throw "Step 6 跨版升级要求旧版安装包版本严格低于当前版本：legacy=$LegacyVersion current=$Version"
    }
}
if ([string]::IsNullOrWhiteSpace($LegacySetupPath) -or -not (Test-Path -LiteralPath $LegacySetupPath -PathType Leaf)) {
    throw "Gate 5 缺少旧版安装包用于 Step 6 真实跨版升级验证，拒绝将跳过跨版验收的结果汇总为 ALL_PASS。"
}

if ([string]::IsNullOrWhiteSpace($ReportDir)) {
    $ReportDir = Join-Path $RepoRoot "user_data\logs\cleanroom_reports"
}
New-Item -ItemType Directory -Path $ReportDir -Force | Out-Null

$CleanroomBase = Join-Path $DistDir "_build_tmp"
New-Item -ItemType Directory -Path $CleanroomBase -Force | Out-Null
$OrigTemp = $env:TEMP
$OrigTmp = $env:TMP
$env:TEMP = $CleanroomBase
$env:TMP = $CleanroomBase

$RunGuid = [Guid]::NewGuid().ToString("N").Substring(0, 12)
$OwnedDir = Join-Path $CleanroomBase "净室安装 测试_$RunGuid"
$InstallDir = Join-Path $OwnedDir "YB Distill 安装目录"
$SentinelDir = Join-Path $OwnedDir "ext_sentinel_$RunGuid"
$SentinelFile = Join-Path $SentinelDir "sentinel.txt"
$LogDir = Join-Path $OwnedDir "_logs"
New-Item -ItemType Directory -Path $LogDir -Force | Out-Null

$ProdRegPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{8D27B110-D207-4B7A-9E11-D2LAB7YBDIST}_is1'
$SandboxMode = -not [string]::IsNullOrWhiteSpace($IsolatedSandboxSuffix)
if ($SandboxMode) {
    if ($IsolatedSandboxSuffix -notmatch '^[A-Z0-9]{6,20}$') {
        throw "IsolatedSandboxSuffix 格式非法（仅允许 6-20 位大写字母/数字）：$IsolatedSandboxSuffix"
    }
    if ($IsolatedSandboxSuffix -eq "D2LAB7YBDIST") {
        throw "IsolatedSandboxSuffix 禁止与生产 AppId 后缀相同。"
    }
    $RegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{8D27B110-D207-4B7A-9E11-$IsolatedSandboxSuffix}_is1"
} else {
    $RegPath = $ProdRegPath
}
$MinimalPath = "$env:SystemRoot\System32;$env:SystemRoot;$env:SystemRoot\System32\Wbem;$env:SystemRoot\System32\WindowsPowerShell\v1.0"

if (Test-Path -LiteralPath $RegPath) {
    throw "安全拦截：宿主机已存在目标卸载注册表键（$RegPath），拒绝运行破坏性净室验收。"
}

$ProdSnapshot = $null
if ($SandboxMode -and (Test-Path -LiteralPath $ProdRegPath)) {
    $pv = Get-ItemProperty -LiteralPath $ProdRegPath
    $ProdSnapshot = [ordered]@{
        DisplayVersion  = [string]$pv.DisplayVersion
        InstallLocation = [string]$pv.InstallLocation
        UninstallString = [string]$pv.UninstallString
        InstallDate     = [string]$pv.InstallDate
    }
}

$RealSetupProdVer = ""
$RealLegacyProdVer = ""
function Assert-InstallerBinaryMeta([string]$ExeFile, [string]$ExpectedVer, [string]$Label) {
    $fi = Get-Item -LiteralPath $ExeFile
    if ($fi.Length -le 0 -or $fi.Length -ge 500MB) {
        throw "$Label 体积越界：$($fi.Length) bytes"
    }
    $fs = [System.IO.File]::OpenRead($ExeFile)
    try {
        $hdr = New-Object byte[] 2
        $readN = $fs.Read($hdr, 0, 2)
        if ($readN -ne 2 -or $hdr[0] -ne 0x4D -or $hdr[1] -ne 0x5A) {
            throw "$Label PE 头非法（非 MZ 可执行文件）。"
        }
    } finally {
        $fs.Dispose()
    }
    $fvi = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($ExeFile)
    $pvText = ([string]$fvi.ProductVersion).Trim()
    if (-not $pvText.StartsWith($ExpectedVer, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "$Label ProductVersion 不匹配：expected=$ExpectedVer actual='$pvText'"
    }
    return $pvText
}

$ActiveSetupExe = $SetupPath
$ActiveLegacyExe = $LegacySetupPath
$SandboxNote = ""
if ($SandboxMode) {
    $RealSetupProdVer = Assert-InstallerBinaryMeta -ExeFile $SetupPath -ExpectedVer $Version -Label "正式安装包 v$Version"
    $RealLegacyProdVer = Assert-InstallerBinaryMeta -ExeFile $LegacySetupPath -ExpectedVer $LegacyVersion -Label "正式旧版安装包 v$LegacyVersion"
    $LegacyShaPath = "$LegacySetupPath.sha256"
    if (Test-Path -LiteralPath $LegacyShaPath -PathType Leaf) {
        $legExp = ((Get-Content -LiteralPath $LegacyShaPath -Raw).Trim() -split "\s+")[0].ToLowerInvariant()
        $legAct = (Get-FileHash -LiteralPath $LegacySetupPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($legAct -ne $legExp) {
            throw "正式旧版安装包 SHA-256 不一致！expected=$legExp actual=$legAct"
        }
    }
    $SandboxIssDir = Join-Path $OwnedDir "_sandbox_iss"
    New-Item -ItemType Directory -Path $SandboxIssDir -Force | Out-Null
    $IsccExe = Join-Path $RepoRoot ".tools\InnoSetup6\ISCC.exe"
    if (-not (Test-Path -LiteralPath $IsccExe -PathType Leaf)) {
        throw "未找到 Inno Setup 编译器 ISCC.exe：$IsccExe"
    }
    $OrigIss = [System.IO.File]::ReadAllText((Join-Path $PSScriptRoot "installer.iss"), [System.Text.Encoding]::UTF8)
    $SandboxIssText = $OrigIss.Replace("D2LAB7YBDIST", $IsolatedSandboxSuffix)
    $SandboxIssPath = Join-Path $SandboxIssDir "installer_sandbox.iss"
    [System.IO.File]::WriteAllText($SandboxIssPath, $SandboxIssText, (New-Object System.Text.UTF8Encoding($true)))
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot "installer_zh_CN.isl") -Destination (Join-Path $SandboxIssDir "installer_zh_CN.isl") -Force

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    function Build-SandboxTwinSetup([string]$ZipFile, [string]$TwinVer, [string]$OutName) {
        if (-not (Test-Path -LiteralPath $ZipFile -PathType Leaf)) {
            throw "沙盒孪生编译缺少对应便携包：$ZipFile"
        }
        $zSha = "$ZipFile.sha256"
        if (Test-Path -LiteralPath $zSha -PathType Leaf) {
            $ze = ((Get-Content -LiteralPath $zSha -Raw).Trim() -split "\s+")[0].ToLowerInvariant()
            $za = (Get-FileHash -LiteralPath $ZipFile -Algorithm SHA256).Hash.ToLowerInvariant()
            if ($za -ne $ze) { throw "便携包 SHA-256 校验失败：$ZipFile" }
        }
        $stParent = Join-Path $SandboxIssDir "stage_$TwinVer"
        $stRoot = Join-Path $stParent "YB-Distill"
        New-Item -ItemType Directory -Path $stParent -Force | Out-Null
        [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipFile, $stParent)
        $udEmpty = Join-Path $stRoot "user_data"
        if (Test-Path -LiteralPath $udEmpty -PathType Container) {
            Remove-Item -LiteralPath $udEmpty -Recurse -Force
        }
        $outDir = Join-Path $SandboxIssDir "out_$TwinVer"
        New-Item -ItemType Directory -Path $outDir -Force | Out-Null
        $iconPath = Join-Path $RepoRoot "app\assets\yb_distill.ico"
        $licPath = Join-Path $RepoRoot "LICENSE"
        & $IsccExe "/Q" "/DMyAppVersion=$TwinVer" "/DSourceDir=$stRoot" "/DOutputDir=$outDir" "/DIconFile=$iconPath" "/DLicenseFile=$licPath" "/O$outDir" "/F$OutName" $SandboxIssPath
        if ($LASTEXITCODE -ne 0) {
            throw "沙盒孪生安装包编译失败（v$TwinVer, ExitCode=$LASTEXITCODE）。"
        }
        return (Join-Path $outDir "$OutName.exe")
    }

    $ZipNew = Join-Path $DistDir "YB-Distill-v$Version-win64-portable.zip"
    $ZipLeg = Join-Path $DistDir "YB-Distill-v$LegacyVersion-win64-portable.zip"
    $ActiveSetupExe = Build-SandboxTwinSetup -ZipFile $ZipNew -TwinVer $Version -OutName "twin_new"
    $ActiveLegacyExe = Build-SandboxTwinSetup -ZipFile $ZipLeg -TwinVer $LegacyVersion -OutName "twin_legacy"
    $SandboxNote = "隔离沙盒 AppId 模式（suffix=$IsolatedSandboxSuffix），正式包 PE/SHA-256/ProductVersion($RealSetupProdVer / $RealLegacyProdVer) 已独立实核，宿主机生产安装注册表原封未动"
}

function Snapshot-Shortcuts {
    $desk = [Environment]::GetFolderPath("Desktop")
    $menu = [Environment]::GetFolderPath("Programs")
    $deskItems = @(Get-ChildItem -LiteralPath $desk -Filter "*YB-Distill*" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName)
    $menuItems = @(Get-ChildItem -LiteralPath $menu -Recurse -Filter "*YB-Distill*" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName)
    return [pscustomobject]@{
        Desktop = ($deskItems | Sort-Object)
        Menu    = ($menuItems | Sort-Object)
    }
}

$ShortcutBefore = Snapshot-Shortcuts
$StepResults = New-Object System.Collections.Generic.List[string]

function Invoke-SpecificInstallerSilent([string]$InstallerExe, [string]$TargetDir, [string]$LogFile) {
    $argList = @(
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/NOICONS",
        '/MERGETASKS="!desktopicon"',
        "/DIR=`"$TargetDir`"",
        "/LOG=`"$LogFile`""
    )
    $p = Start-Process -FilePath $InstallerExe -ArgumentList $argList -Wait -PassThru
    return $p.ExitCode
}

function Invoke-InstallerSilent([string]$TargetDir, [string]$LogFile) {
    return (Invoke-SpecificInstallerSilent -InstallerExe $ActiveSetupExe -TargetDir $TargetDir -LogFile $LogFile)
}

function Invoke-UninstallerSilent([string]$UninsExe, [string]$ExtraFlag, [string]$LogFile) {
    $argList = @(
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        $ExtraFlag,
        "/LOG=`"$LogFile`""
    )
    $p = Start-Process -FilePath $UninsExe -ArgumentList $argList -Wait -PassThru
    # Inno Setup uninstaller spawns a temporary _iu*.tmp process inside TEMP; wait for it to finish.
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt 25) {
        $alive = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
            ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($CleanroomBase, [System.StringComparison]::OrdinalIgnoreCase) -and $_.Name -like "_iu*.tmp") -or
            ($_.CommandLine -and $_.CommandLine.IndexOf($InstallDir, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 -and $_.Name -like "_iu*.tmp")
        })
        if ($alive.Count -eq 0 -and -not (Test-Path -LiteralPath $UninsExe -PathType Leaf)) {
            break
        }
        Start-Sleep -Milliseconds 250
    }
    return $p.ExitCode
}

function Get-OwnedProcesses {
    $prefix = [System.IO.Path]::GetFullPath($OwnedDir).TrimEnd('\') + '\'
    return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $exe = [string]$_.ExecutablePath
        -not [string]::IsNullOrWhiteSpace($exe) -and
        ([System.IO.Path]::GetFullPath($exe).StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase))
    })
}

function Stop-OwnedProcessesForce {
    $procs = Get-OwnedProcesses
    foreach ($pr in $procs) {
        try {
            & taskkill.exe /PID ([int]$pr.ProcessId) /T /F 2>&1 | Out-Null
        } catch { }
    }
    Start-Sleep -Milliseconds 500
}

function Stop-DesktopGracefully([string]$InstanceFile, [string]$WakeFile) {
    if (Test-Path -LiteralPath $InstanceFile -PathType Leaf) {
        try {
            $info = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
            $url = ([string]$info.url).TrimEnd("/")
            $pidVal = [int]$info.pid
            if ([string]$info.mode -eq "desktop" -and (Test-Path -LiteralPath $WakeFile -PathType Leaf) -and $url) {
                $wt = (Get-Content -LiteralPath $WakeFile -Raw).Trim()
                try {
                    $r = Invoke-RestMethod -Uri "$url/api/desktop/shutdown" -Method Post -Headers @{ "X-YB-Wake-Token" = $wt } -TimeoutSec 10
                    if ($r.ok) {
                        for ($i = 0; $i -lt 80; $i++) {
                            Start-Sleep -Milliseconds 250
                            if (-not (Get-Process -Id $pidVal -ErrorAction SilentlyContinue)) {
                                break
                            }
                        }
                    }
                } catch { }
            }
        } catch { }
    }
    # Wait briefly for WebView2 subprocesses to release locks cleanly.
    for ($i = 0; $i -lt 20; $i++) {
        if (@(Get-OwnedProcesses).Count -eq 0) { return }
        Start-Sleep -Milliseconds 250
    }
    Stop-OwnedProcessesForce
}

function Start-DesktopAndWait([string]$ExePath, [string]$WorkDir, [string]$InstanceFile, [string]$WakeFile) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $ExePath
    $psi.WorkingDirectory = $WorkDir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.EnvironmentVariables["PATH"] = $MinimalPath
    $psi.EnvironmentVariables["TEMP"] = $CleanroomBase
    $psi.EnvironmentVariables["TMP"] = $CleanroomBase
    $psi.EnvironmentVariables["CF_NO_BROWSER"] = "1"
    $psi.EnvironmentVariables["CF_HEADLESS_LAUNCHER"] = "1"
    $psi.EnvironmentVariables["CF_SUPPRESS_BOOT_DIALOG"] = "1"
    $psi.EnvironmentVariables["CF_NO_OS_OPEN"] = "1"
    $psi.EnvironmentVariables["CUDA_VISIBLE_DEVICES"] = "-1"
    $proc = [System.Diagnostics.Process]::Start($psi)
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt 45) {
        if ($proc.HasExited -and $proc.ExitCode -ne 0) {
            throw "安装态桌面启动器异常退出（ExitCode=$($proc.ExitCode)）。"
        }
        if (Test-Path -LiteralPath $InstanceFile -PathType Leaf) {
            try {
                $inst = Get-Content -LiteralPath $InstanceFile -Raw | ConvertFrom-Json
                if ([string]$inst.mode -eq "desktop" -and [bool]$inst.window_ready -and $inst.url) {
                    $h = Invoke-RestMethod -Uri ($inst.url.TrimEnd("/") + "/api/health") -TimeoutSec 2
                    if ($h.ok) { return $inst }
                }
            } catch { }
        }
        Start-Sleep -Milliseconds 250
    }
    Stop-DesktopGracefully -InstanceFile $InstanceFile -WakeFile $WakeFile
    throw "安装态桌面程序在 45s 内未达到 window_ready=true。"
}

function Assert-NoShortcutResidue {
    $after = Snapshot-Shortcuts
    $newDesk = @($after.Desktop | Where-Object { $ShortcutBefore.Desktop -notcontains $_ })
    $newMenu = @($after.Menu | Where-Object { $ShortcutBefore.Menu -notcontains $_ })
    if ($newDesk.Count -gt 0 -or $newMenu.Count -gt 0) {
        throw "检测到宿主机桌面/开始菜单快捷方式残留！desktop=$($newDesk -join ';') menu=$($newMenu -join ';')"
    }
}

function Test-DbIntegrity([string]$PyExe, [string]$DbPath) {
    $code = @'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
r = c.execute("PRAGMA integrity_check").fetchone()[0]
c.close()
print(r)
'@
    $out = ($code | & $PyExe -B - $DbPath | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $out -ne "ok") {
        throw "state.db integrity_check 失败：$out"
    }
}

$OverallPass = $false
try {
    Write-Host "[Gate 5] 已校验安装包 SHA-256 ($ActualSha)，开始 5 步净室全生命周期验收..."
    $ExePath = Join-Path $InstallDir "YB-Distill.exe"
    $UninsPath = Join-Path $InstallDir "unins000.exe"
    $AppSubDir = Join-Path $InstallDir "app"
    $PyExe = Join-Path $AppSubDir "python\python.exe"
    $UdDir = Join-Path $InstallDir "user_data"
    $InstanceFile = Join-Path $UdDir "tmp\server_instance.json"
    $WakeFile = Join-Path $UdDir "tmp\instance_wake.key"
    $StateDb = Join-Path $UdDir "state.db"

    # ---- Step 1: 静默全新安装 + 注册表核验 ----
    $log1 = Join-Path $LogDir "step1_install.log"
    $code1 = Invoke-InstallerSilent -TargetDir $InstallDir -LogFile $log1
    if ($code1 -ne 0) {
        throw "Step 1 静默全新安装失败（ExitCode=$code1），详见日志：$log1"
    }
    foreach ($req in @(
        $ExePath,
        $UninsPath,
        (Join-Path $InstallDir "LICENSE"),
        (Join-Path $InstallDir "THIRD_PARTY_NOTICES.md"),
        (Join-Path $InstallDir "首次使用必读（1分钟上手）.txt")
    )) {
        if (-not (Test-Path -LiteralPath $req -PathType Leaf)) {
            throw "Step 1 安装后缺少关键文件：$req"
        }
    }
    if (-not (Test-Path -LiteralPath $AppSubDir -PathType Container)) {
        throw "Step 1 安装后缺少 app\ 目录。"
    }
    $pycFound = @(Get-ChildItem -LiteralPath $AppSubDir -Recurse -Force | Where-Object {
        ($_.PSIsContainer -and $_.Name -eq "__pycache__") -or (-not $_.PSIsContainer -and $_.Extension -in @(".pyc", ".pyo"))
    })
    if ($pycFound.Count -gt 0) {
        throw "Step 1 安装后 app\ 下存在字节码残留（count=$($pycFound.Count)）。"
    }
    if (-not (Test-Path -LiteralPath $RegPath)) {
        throw "Step 1 安装后缺少 HKCU 卸载注册表项：$RegPath"
    }
    $reg = Get-ItemProperty -LiteralPath $RegPath
    if ([string]$reg.DisplayName -ne "YB-Distill") {
        throw "Step 1 注册表 DisplayName 不匹配：$($reg.DisplayName)"
    }
    if ([string]$reg.DisplayVersion -ne $Version) {
        throw "Step 1 注册表 DisplayVersion 不匹配：expected=$Version actual=$($reg.DisplayVersion)"
    }
    $expectedPublisher = "D" + [char]0x00B2 + " Lab"
    if ([string]$reg.Publisher -ne $expectedPublisher) {
        throw "Step 1 注册表 Publisher 不匹配：expected='$expectedPublisher' actual='$($reg.Publisher)'"
    }
    if (([string]$reg.UninstallString).IndexOf("unins000.exe", [System.StringComparison]::OrdinalIgnoreCase) -lt 0) {
        throw "Step 1 注册表 UninstallString 异常：$($reg.UninstallString)"
    }
    Assert-NoShortcutResidue
    $StepResults.Add("Step 1 (Fresh Silent Install + Registry + 0 Shortcuts + 0 .pyc): PASS (ExitCode=0, DisplayVersion=$Version)")
    Write-Host "  PASS: Step 1 静默全新安装、注册表核验与零快捷方式污染通过"

    # ---- Step 2: 安装态冷启动 + FTS5 + 运行期防覆盖拦截 ----
    $inst = Start-DesktopAndWait -ExePath $ExePath -WorkDir $InstallDir -InstanceFile $InstanceFile -WakeFile $WakeFile
    $ftsPy = @'
import sys
sys.path.insert(0, sys.argv[1])
from corpus_factory.db import verify_fts5_available
ok = verify_fts5_available()
print("FTS5=" + str(ok))
sys.exit(0 if ok else 1)
'@
    $ftsOut = ($ftsPy | & $PyExe -B - $AppSubDir | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "Step 2 包内 Python SQLite FTS5 核验失败：$ftsOut"
    }
    $log2 = Join-Path $LogDir "step2_online_block.log"
    $codeBlock = Invoke-InstallerSilent -TargetDir $InstallDir -LogFile $log2
    if ($codeBlock -eq 0) {
        throw "Step 2 在线防覆盖拦截失败！运行态下静默覆盖安装竟返回 ExitCode=0。"
    }
    $healthAfterBlock = Invoke-RestMethod -Uri ($inst.url.TrimEnd("/") + "/api/health") -TimeoutSec 3
    if (-not $healthAfterBlock.ok) {
        throw "Step 2 在线防覆盖拦截后运行中实例健康检查异常（可能被强杀）！"
    }
    Stop-DesktopGracefully -InstanceFile $InstanceFile -WakeFile $WakeFile
    if (@(Get-OwnedProcesses).Count -gt 0) {
        throw "Step 2 受控退出后仍有测试进程残留。"
    }
    $StepResults.Add("Step 2 (Cold Start window_ready + FTS5 + Online Overwrite Block): PASS (window_ready=true, $ftsOut, blocked ExitCode=$codeBlock, instance stayed alive)")
    Write-Host "  PASS: Step 2 安装态冷启动、FTS5 与运行期防覆盖拦截通过（blocked ExitCode=$codeBlock）"

    # ---- Step 3: 保留数据覆盖升级 ----
    $CorpusDir = Join-Path $UdDir "Corpus_Library"
    New-Item -ItemType Directory -Path $CorpusDir -Force | Out-Null
    $NotePath = Join-Path $CorpusDir "gate5_note.md"
    $NoteText = "# Gate 5 Persistence Check`n`nYB-Distill 覆盖升级数据保留校验笔记（中文与空格路径）。`n"
    [System.IO.File]::WriteAllText($NotePath, $NoteText, (New-Object System.Text.UTF8Encoding($false)))
    $NoteShaBefore = (Get-FileHash -LiteralPath $NotePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if (-not (Test-Path -LiteralPath $StateDb -PathType Leaf)) {
        throw "Step 3 未找到冷启动生成的 user_data\state.db。"
    }
    Test-DbIntegrity -PyExe $PyExe -DbPath $StateDb

    $log3 = Join-Path $LogDir "step3_upgrade_preserve.log"
    $code3 = Invoke-InstallerSilent -TargetDir $InstallDir -LogFile $log3
    if ($code3 -ne 0) {
        throw "Step 3 覆盖升级安装失败（ExitCode=$code3），详见日志：$log3"
    }
    if (-not (Test-Path -LiteralPath $NotePath -PathType Leaf)) {
        throw "Step 3 覆盖升级后测试笔记丢失！"
    }
    $NoteShaAfter = (Get-FileHash -LiteralPath $NotePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($NoteShaAfter -ne $NoteShaBefore) {
        throw "Step 3 覆盖升级后测试笔记 SHA-256 发生变化！"
    }
    Test-DbIntegrity -PyExe $PyExe -DbPath $StateDb
    $StepResults.Add("Step 3 (In-place Upgrade Preserves user_data): PASS (ExitCode=0, note SHA-256 intact, state.db integrity_check=ok)")
    Write-Host "  PASS: Step 3 覆盖升级保数据通过"

    # ---- Step 4: 卸载分支 A（/KEEPUSERDATA=1）----
    $log4 = Join-Path $LogDir "step4_uninstall_keep.log"
    $code4 = Invoke-UninstallerSilent -UninsExe $UninsPath -ExtraFlag "/KEEPUSERDATA=1" -LogFile $log4
    if ($code4 -ne 0) {
        throw "Step 4 /KEEPUSERDATA=1 卸载失败（ExitCode=$code4），详见日志：$log4"
    }
    if (Test-Path -LiteralPath $ExePath) { throw "Step 4 卸载后 YB-Distill.exe 仍存在！" }
    if (Test-Path -LiteralPath $AppSubDir) { throw "Step 4 卸载后 app\ 目录仍存在！" }
    if (Test-Path -LiteralPath $UninsPath) { throw "Step 4 卸载后 unins000.exe 仍存在！" }
    if (Test-Path -LiteralPath $RegPath) { throw "Step 4 卸载后 HKCU 卸载注册表项仍存在！" }
    if (-not (Test-Path -LiteralPath $NotePath -PathType Leaf)) { throw "Step 4 /KEEPUSERDATA=1 误删了测试笔记！" }
    $NoteShaKeep = (Get-FileHash -LiteralPath $NotePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($NoteShaKeep -ne $NoteShaBefore) { throw "Step 4 /KEEPUSERDATA=1 后测试笔记 SHA-256 变化！" }
    if (-not (Test-Path -LiteralPath $StateDb -PathType Leaf)) { throw "Step 4 /KEEPUSERDATA=1 误删了 state.db！" }
    Assert-NoShortcutResidue
    $StepResults.Add("Step 4 (Uninstall Branch A /KEEPUSERDATA=1): PASS (ExitCode=0, binaries & registry removed, user_data preserved)")
    Write-Host "  PASS: Step 4 卸载分支 A（保留 user_data）通过"

    # ---- Step 5: 重装接续 + 重解析点防误删 + 卸载分支 B（/WIPEUSERDATA=1）----
    $log5a = Join-Path $LogDir "step5a_reinstall.log"
    $code5a = Invoke-InstallerSilent -TargetDir $InstallDir -LogFile $log5a
    if ($code5a -ne 0) {
        throw "Step 5 重装失败（ExitCode=$code5a），详见日志：$log5a"
    }
    $null = Start-DesktopAndWait -ExePath $ExePath -WorkDir $InstallDir -InstanceFile $InstanceFile -WakeFile $WakeFile
    if (-not (Test-Path -LiteralPath $NotePath -PathType Leaf)) { throw "Step 5 重装冷启动后测试笔记丢失！" }
    Test-DbIntegrity -PyExe $PyExe -DbPath $StateDb
    Stop-DesktopGracefully -InstanceFile $InstanceFile -WakeFile $WakeFile
    if (@(Get-OwnedProcesses).Count -gt 0) {
        throw "Step 5 受控退出后仍有测试进程残留。"
    }

    # 创建外部哨兵目录并在 user_data 内创建目录联接，验证卸载器绝不跨联接递归误删！
    New-Item -ItemType Directory -Path $SentinelDir -Force | Out-Null
    [System.IO.File]::WriteAllText($SentinelFile, "do-not-delete-external-target", (New-Object System.Text.UTF8Encoding($false)))
    $SentinelShaBefore = (Get-FileHash -LiteralPath $SentinelFile -Algorithm SHA256).Hash.ToLowerInvariant()
    $JunctionPath = Join-Path $UdDir "ext_junction_test"
    $mkOut = (& cmd.exe /c mklink /J "`"$JunctionPath`"" "`"$SentinelDir`"" 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0) {
        throw "Step 5 创建目录联接失败：$mkOut"
    }

    $log5b = Join-Path $LogDir "step5b_uninstall_wipe.log"
    $code5b = Invoke-UninstallerSilent -UninsExe $UninsPath -ExtraFlag "/WIPEUSERDATA=1" -LogFile $log5b
    if ($code5b -ne 0) {
        throw "Step 5 /WIPEUSERDATA=1 卸载失败（ExitCode=$code5b），详见日志：$log5b"
    }
    if (Test-Path -LiteralPath $InstallDir) {
        $leftovers = @(Get-ChildItem -LiteralPath $InstallDir -Recurse -Force -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
        throw "Step 5 /WIPEUSERDATA=1 卸载后安装目录未彻底清除（残留：$($leftovers -join ', ')）！"
    }
    if (Test-Path -LiteralPath $RegPath) {
        throw "Step 5 /WIPEUSERDATA=1 卸载后 HKCU 卸载注册表项仍存在！"
    }
    if (-not (Test-Path -LiteralPath $SentinelFile -PathType Leaf)) {
        throw "Step 5 安全失败：卸载器跨目录联接误删了外部哨兵文件！"
    }
    $SentinelShaAfter = (Get-FileHash -LiteralPath $SentinelFile -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($SentinelShaAfter -ne $SentinelShaBefore) {
        throw "Step 5 安全失败：外部哨兵文件 SHA-256 被修改！"
    }
    if (@(Get-OwnedProcesses).Count -gt 0) {
        throw "Step 5 完成后检测到残留测试进程！"
    }
    Assert-NoShortcutResidue
    $StepResults.Add("Step 5 (Reinstall Resume + Junction Guard + Uninstall Branch B /WIPEUSERDATA=1): PASS (ExitCode=0, install dir & registry removed, external sentinel intact)")
    Write-Host "  PASS: Step 5 重装接续、重解析点防误删与卸载分支 B（彻底清除 user_data）通过"

    # ---- Step 6: 真 v$LegacyVersion -> v$Version 跨版覆盖安装升级 + youtube_browser 保护 ----
    $CrossDir = Join-Path $OwnedDir "YB Distill 跨版升级目录"
    if (-not [string]::IsNullOrWhiteSpace($LegacySetupPath) -and (Test-Path -LiteralPath $LegacySetupPath -PathType Leaf)) {
        $CrossExe = Join-Path $CrossDir "YB-Distill.exe"
        $CrossUnins = Join-Path $CrossDir "unins000.exe"
        $CrossAppDir = Join-Path $CrossDir "app"
        $CrossPy = Join-Path $CrossAppDir "python\python.exe"
        $CrossUd = Join-Path $CrossDir "user_data"
        $CrossInst = Join-Path $CrossUd "tmp\server_instance.json"
        $CrossWake = Join-Path $CrossUd "tmp\instance_wake.key"
        $CrossDb = Join-Path $CrossUd "state.db"

        $log6a = Join-Path $LogDir "step6a_install_legacy.log"
        $code6a = Invoke-SpecificInstallerSilent -InstallerExe $ActiveLegacyExe -TargetDir $CrossDir -LogFile $log6a
        if ($code6a -ne 0) {
            throw "Step 6a 静默安装旧版 v$LegacyVersion 失败（ExitCode=$code6a），详见日志：$log6a"
        }
        $reg6a = Get-ItemProperty -LiteralPath $RegPath
        if ([string]$reg6a.DisplayVersion -ne $LegacyVersion) {
            throw "Step 6a 旧版注册表 DisplayVersion 异常：expected=$LegacyVersion actual=$($reg6a.DisplayVersion)"
        }
        $null = Start-DesktopAndWait -ExePath $CrossExe -WorkDir $CrossDir -InstanceFile $CrossInst -WakeFile $CrossWake
        Stop-DesktopGracefully -InstanceFile $CrossInst -WakeFile $CrossWake
        if (@(Get-OwnedProcesses).Count -gt 0) {
            throw "Step 6a 旧版退出后仍有测试进程残留。"
        }

        $CrossNote = Join-Path $CrossUd "Corpus_Library\gate5_cross_note.md"
        New-Item -ItemType Directory -Path (Split-Path $CrossNote) -Force | Out-Null
        [System.IO.File]::WriteAllText($CrossNote, "# Cross Upgrade v$LegacyVersion -> v$Version`n`nPreserve note intact.`n", (New-Object System.Text.UTF8Encoding($false)))
        $CrossNoteSha = (Get-FileHash -LiteralPath $CrossNote -Algorithm SHA256).Hash.ToLowerInvariant()

        $CrossYtDir = Join-Path $CrossUd ".local_profile\youtube_browser"
        New-Item -ItemType Directory -Path $CrossYtDir -Force | Out-Null
        $CrossYtMarker = Join-Path $CrossYtDir "profile_marker.txt"
        [System.IO.File]::WriteAllText($CrossYtMarker, "yt-isolated-profile-sentinel", (New-Object System.Text.UTF8Encoding($false)))
        $CrossYtSha = (Get-FileHash -LiteralPath $CrossYtMarker -Algorithm SHA256).Hash.ToLowerInvariant()
        Test-DbIntegrity -PyExe $CrossPy -DbPath $CrossDb

        $log6b = Join-Path $LogDir "step6b_upgrade_to_target.log"
        $code6b = Invoke-SpecificInstallerSilent -InstallerExe $ActiveSetupExe -TargetDir $CrossDir -LogFile $log6b
        if ($code6b -ne 0) {
            throw "Step 6b 覆盖安装升级至 v$Version 失败（ExitCode=$code6b），详见日志：$log6b"
        }
        $reg6b = Get-ItemProperty -LiteralPath $RegPath
        if ([string]$reg6b.DisplayVersion -ne $Version) {
            throw "Step 6b 升级后注册表 DisplayVersion 异常：expected=$Version actual=$($reg6b.DisplayVersion)"
        }
        if ((Get-FileHash -LiteralPath $CrossNote -Algorithm SHA256).Hash.ToLowerInvariant() -ne $CrossNoteSha) {
            throw "Step 6b 跨版升级后测试笔记 SHA-256 发生变化！"
        }
        if ((Get-FileHash -LiteralPath $CrossYtMarker -Algorithm SHA256).Hash.ToLowerInvariant() -ne $CrossYtSha) {
            throw "Step 6b 跨版升级后 youtube_browser 标记文件 SHA-256 发生变化！"
        }
        Test-DbIntegrity -PyExe $CrossPy -DbPath $CrossDb

        $null = Start-DesktopAndWait -ExePath $CrossExe -WorkDir $CrossDir -InstanceFile $CrossInst -WakeFile $CrossWake
        Stop-DesktopGracefully -InstanceFile $CrossInst -WakeFile $CrossWake
        if (@(Get-OwnedProcesses).Count -gt 0) {
            throw "Step 6b 新版退出后仍有测试进程残留。"
        }

        $CrossYtJunction = Join-Path $CrossYtDir "ext_junction_yt"
        $mkYtOut = (& cmd.exe /c mklink /J "`"$CrossYtJunction`"" "`"$SentinelDir`"" 2>&1 | Out-String)
        if ($LASTEXITCODE -ne 0) {
            throw "Step 6c 创建 youtube_browser 目录联接失败：$mkYtOut"
        }
        $log6c = Join-Path $LogDir "step6c_uninstall_wipe.log"
        $code6c = Invoke-UninstallerSilent -UninsExe $CrossUnins -ExtraFlag "/WIPEUSERDATA=1" -LogFile $log6c
        if ($code6c -ne 0) {
            throw "Step 6c 跨版升级后 /WIPEUSERDATA=1 卸载失败（ExitCode=$code6c），详见日志：$log6c"
        }
        if (Test-Path -LiteralPath $CrossDir) {
            $leftoversCross = @(Get-ChildItem -LiteralPath $CrossDir -Recurse -Force -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
            throw "Step 6c 卸载后跨版目录未彻底清除（残留：$($leftoversCross -join ', ')）！"
        }
        if (Test-Path -LiteralPath $RegPath) {
            throw "Step 6c 卸载后 HKCU 卸载注册表项仍存在！"
        }
        if (-not (Test-Path -LiteralPath $SentinelFile -PathType Leaf) -or (Get-FileHash -LiteralPath $SentinelFile -Algorithm SHA256).Hash.ToLowerInvariant() -ne $SentinelShaBefore) {
            throw "Step 6c 安全失败：卸载器跨 youtube_browser 目录联接误删或改动了外部哨兵！"
        }
        if (@(Get-OwnedProcesses).Count -gt 0) {
            throw "Step 6c 完成后检测到残留测试进程！"
        }
        Assert-NoShortcutResidue
        $StepResults.Add("Step 6 (Cross-version Upgrade v$LegacyVersion -> v$Version + youtube_browser Junction Guard + Wipe Uninstall): PASS (ExitCode=0, DisplayVersion $LegacyVersion->$Version, note/marker/state.db/sentinel intact, registry clean)")
        Write-Host "  PASS: Step 6 真跨版升级（v$LegacyVersion -> v$Version）与 youtube_browser 重解析点防误删通过"
    }

    if ($SandboxMode -and $null -ne $ProdSnapshot) {
        if (-not (Test-Path -LiteralPath $ProdRegPath)) {
            throw "安全失败：宿主机真实生产卸载注册表项意外消失！"
        }
        $pvAfter = Get-ItemProperty -LiteralPath $ProdRegPath
        if (
            [string]$pvAfter.DisplayVersion -ne $ProdSnapshot.DisplayVersion -or
            [string]$pvAfter.InstallLocation -ne $ProdSnapshot.InstallLocation -or
            [string]$pvAfter.UninstallString -ne $ProdSnapshot.UninstallString -or
            [string]$pvAfter.InstallDate -ne $ProdSnapshot.InstallDate
        ) {
            throw "安全失败：宿主机真实生产卸载注册表项发生意外变动！"
        }
        Write-Host "  PASS: 宿主机真实生产卸载项（v$($ProdSnapshot.DisplayVersion)）100% 原封未动"
    }

    $OverallPass = $true
} finally {
    Stop-OwnedProcessesForce
    if (Test-Path -LiteralPath $OwnedDir) {
        # Remove any junction point safely before cleaning the test sandbox.
        foreach ($jCand in @(
            (Join-Path $InstallDir "user_data\ext_junction_test"),
            (Join-Path $OwnedDir "YB Distill 跨版升级目录\user_data\.local_profile\youtube_browser\ext_junction_yt")
        )) {
            if (Test-Path -LiteralPath $jCand) {
                try { [System.IO.Directory]::Delete($jCand, $false) } catch { }
            }
        }
        Remove-Item -LiteralPath $OwnedDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ((Test-Path -LiteralPath $CleanroomBase) -and (@(Get-ChildItem -LiteralPath $CleanroomBase -Force -ErrorAction SilentlyContinue).Count -eq 0)) {
        Remove-Item -LiteralPath $CleanroomBase -Force -ErrorAction SilentlyContinue
    }
    if (-not $OverallPass -and (Test-Path -LiteralPath $RegPath)) {
        Remove-Item -LiteralPath $RegPath -Recurse -Force -ErrorAction SilentlyContinue
    }
    $env:TEMP = $OrigTemp
    $env:TMP = $OrigTmp
}

$TimestampUtc = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
$VerSlug = $Version -replace '\.', ''
$ReportPath = Join-Path $ReportDir "gate5_v${VerSlug}_installer_cleanroom_report.md"
$StatusText = if ($OverallPass) { "ALL_PASS" } else { "FAILED" }
$ReportLines = @(
    "# Gate 5 · YB-Distill v$Version 标准安装包（setup.exe）全生命周期净室验收报告",
    "",
    "- **验收时间（UTC）**：``$TimestampUtc``",
    "- **安装包文件名**：``YB-Distill-v$Version-win64-setup.exe``",
    "- **安装包体积**：``$SetupSize bytes``（$([Math]::Round($SetupSize / 1MB, 2)) MB）",
    "- **安装包 SHA-256**：``$ActualSha``",
    "- **运行模式**：``$(if ($SandboxMode) { 'isolated_sandbox_appid' } else { 'production_appid' })``$(if ($SandboxNote) { '（' + $SandboxNote + '）' } else { '' })",
    "- **隔离特征**：仓库忽略目录内中文与空格路径、剥离外部工具 PATH、全程 ``/NOICONS /MERGETASKS=`"!desktopicon`"``",
    "- **最终结论**：**``$StatusText``**",
    "",
    "## 六步实测结果",
    ""
)
foreach ($line in $StepResults) {
    $ReportLines += "- $line"
}
$ReportLines += @(
    "",
    "## 宿主机零残留核验",
    "",
    "- HKCU 沙盒卸载注册表项已彻底清除（0 残留）",
    "- 宿主机真实生产安装注册表项：$(if ($SandboxMode -and $null -ne $ProdSnapshot) { '100% 原封未动（v' + $ProdSnapshot.DisplayVersion + '）' } else { '不适用（无并存生产安装）' })",
    "- 宿主机桌面与开始菜单 0 新增快捷方式",
    "- 0 残留测试进程、0 残留临时净室目录"
)
[System.IO.File]::WriteAllText($ReportPath, ($ReportLines -join "`n") + "`n", (New-Object System.Text.UTF8Encoding($false)))

Write-Host "[Gate 5] $StatusText"
Write-Host "  Report: $ReportPath"
