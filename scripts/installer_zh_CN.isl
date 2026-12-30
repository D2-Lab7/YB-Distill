; YB-Distill Simplified Chinese Language File for Inno Setup 6 (UTF-8 with BOM)
; Zero Unicode Emoji, zero hardcoded host drive paths.

[LangOptions]
LanguageName=简体中文
LanguageID=$0804
LanguageCodePage=936
DialogFontName=Microsoft YaHei UI
DialogFontSize=9
WelcomeFontName=Microsoft YaHei UI
WelcomeFontSize=14

[Messages]

; *** Application titles
SetupAppTitle=安装
SetupWindowTitle=安装 - %1
UninstallAppTitle=卸载
UninstallAppFullTitle=%1 卸载

; *** Misc. common
InformationTitle=信息
ConfirmTitle=确认
ErrorTitle=错误

; *** SetupLdr messages
SetupLdrStartupMessage=将要安装 %1，是否继续？
LdrCannotCreateTemp=无法创建临时文件，安装已中止。
LdrCannotExecTemp=无法在临时目录中执行文件，安装已中止。

; *** Startup error messages
LastErrorMessage=%1。%n%n错误 %2：%3
SetupFileMissing=安装目录中缺少文件 %1。请修复问题或重新获取程序包。
SetupFileCorrupt=安装文件已损坏，请重新获取程序包。
SetupFileCorruptOrWrongVer=安装文件已损坏，或与此版本的安装程序不兼容。请重新获取程序包。
InvalidParameter=命令行中传入了无效参数：%n%n%1
SetupAlreadyRunning=安装程序已在运行中。
WindowsVersionNotSupported=此程序不支持当前运行的 Windows 版本。
OnlyOnTheseArchitectures=此程序仅支持以下处理器架构的 Windows 系统：%n%n%1
SetupAppRunningError=检测到 %1 正在运行。%n%n请先关闭所有实例，然后点击「确定」继续，或点击「取消」退出。
UninstallAppRunningError=检测到 %1 正在运行。%n%n请先关闭所有实例，然后点击「确定」继续，或点击「取消」退出。

; *** Misc. errors
ErrorCreatingDir=安装程序无法创建目录“%1”
ErrorTooManyFilesInDir=无法在目录“%1”中创建文件，因为其中包含的文件过多。

; *** Setup common messages
ExitSetupTitle=退出安装
ExitSetupMessage=安装尚未完成。如果现在退出，程序将不会被安装。%n%n你可以稍后重新运行安装程序以完成安装。%n%n确定要退出安装吗？
AboutSetupMenuItem=关于安装程序(&A)...
AboutSetupTitle=关于安装程序
AboutSetupMessage=%1 版本 %2%n%3%n%n%1 主页：%n%4

; *** Buttons
ButtonBack=< 上一步(&B)
ButtonNext=下一步(&N) >
ButtonInstall=安装(&I)
ButtonOK=确定
ButtonCancel=取消
ButtonYes=是(&Y)
ButtonYesToAll=全是(&A)
ButtonNo=否(&N)
ButtonNoToAll=全否(&O)
ButtonFinish=完成(&F)
ButtonBrowse=浏览(&B)...
ButtonWizardBrowse=浏览(&R)...
ButtonNewFolder=新建文件夹(&M)

; *** Select Language dialog
SelectLanguageTitle=选择安装语言
SelectLanguageLabel=请选择安装过程中使用的语言。

; *** Common wizard text
ClickNext=点击「下一步」继续，或点击「取消」退出安装。
BrowseDialogTitle=浏览文件夹
BrowseDialogLabel=在以下列表中选择一个文件夹，然后点击「确定」。
NewFolderName=新建文件夹

; *** Welcome page
WelcomeLabel1=欢迎使用 [name] 安装向导
WelcomeLabel2=本向导将在你的计算机上安装 [name/ver]。%n%n建议在继续之前先关闭正在运行的旧版 YB-Distill。

; *** License page
WizardLicense=许可协议
LicenseLabel=在继续之前，请阅读以下重要信息。
LicenseLabel3=请阅读以下许可协议。你必须接受此协议的条款，才能继续安装。
LicenseAccepted=我接受此协议(&A)
LicenseNotAccepted=我不接受此协议(&D)

; *** Select Destination Location page
WizardSelectDir=选择目标位置
SelectDirDesc=应该将 [name] 安装到哪里？
SelectDirLabel3=安装程序将把 [name] 安装到以下文件夹。
SelectDirBrowseLabel=点击「下一步」继续。如需选择其他文件夹，请点击「浏览」。
DiskSpaceGBLabel=至少需要 [gb] GB 可用磁盘空间。
DiskSpaceMBLabel=至少需要 [mb] MB 可用磁盘空间。
CannotInstallToNetworkDrive=安装程序无法安装到网络驱动器。
CannotInstallToUNCPath=安装程序无法安装到 UNC 路径。
InvalidDrive=你选择的驱动器或共享路径不存在或无法访问，请选择其他位置。
DiskSpaceWarningTitle=磁盘空间不足
DiskSpaceWarning=安装至少需要 %1 KB 可用空间，但所选驱动器仅剩 %2 KB。%n%n是否仍要继续？
DirNameTooLong=文件夹名称或路径过长。
InvalidDirName=文件夹名称无效。
DirExistsTitle=文件夹已存在
DirExists=文件夹：%n%n%1%n%n已经存在。是否仍要安装到此文件夹（覆盖升级将保留 user_data 数据）？
DirDoesntExistTitle=文件夹不存在
DirDoesntExist=文件夹：%n%n%1%n%n不存在。是否创建该文件夹？

; *** Select Additional Tasks page
WizardSelectTasks=选择附加任务
SelectTasksDesc=要执行哪些附加任务？
SelectTasksLabel2=请选择在安装 [name] 时希望执行的附加任务，然后点击「下一步」。

; *** Ready to Install page
WizardReady=准备安装
ReadyLabel1=安装程序现已准备好在你的计算机上安装 [name]。
ReadyLabel2a=点击「安装」继续，或点击「上一步」查看和更改设置。
ReadyLabel2b=点击「安装」继续安装。
ReadyMemoDir=目标位置：
ReadyMemoGroup=开始菜单文件夹：
ReadyMemoTasks=附加任务：

; *** Preparing to Install page
WizardPreparing=准备安装
PreparingDesc=安装程序正在准备将 [name] 安装到你的计算机。
CannotContinue=安装无法继续。请点击「取消」退出。
ApplicationsFound=以下应用程序正在使用需要更新的文件。建议允许安装程序自动关闭这些应用程序。
ApplicationsFound2=以下应用程序正在使用需要更新的文件。建议允许安装程序自动关闭这些应用程序。
CloseApplications=自动关闭这些应用程序(&A)
DontCloseApplications=不要关闭这些应用程序(&D)
ErrorCloseApplications=安装程序无法自动关闭所有应用程序。建议先手动关闭相关程序后再继续。

; *** Installing page
WizardInstalling=正在安装
InstallingLabel=请稍候，正在你的计算机上安装 [name]。

; *** Setup Completed page
FinishedHeadingLabel=[name] 安装向导完成
FinishedLabelNoIcons=已在你的计算机上完成 [name] 的安装。
FinishedLabel=已在你的计算机上完成 [name] 的安装。你可以通过桌面或开始菜单快捷方式启动应用。
ClickFinish=点击「完成」退出安装向导。
RunEntryExec=运行 %1
RunEntryShellExec=查看 %1

; *** Installation phase messages
SetupAborted=安装未完成。%n%n请修正问题后重新运行安装程序。
AbortRetryIgnoreRetry=重试(&T)
AbortRetryIgnoreIgnore=忽略错误并继续(&I)
AbortRetryIgnoreCancel=取消安装
RetryCancelRetry=重试(&T)
RetryCancelCancel=取消

; *** Installation status messages
StatusClosingApplications=正在关闭应用程序...
StatusCreateDirs=正在创建目录...
StatusExtractFiles=正在解压文件...
StatusCreateIcons=正在创建快捷方式...
StatusCreateRegistryEntries=正在写入注册表项...
StatusSavingUninstall=正在保存卸载信息...
StatusRunProgram=正在完成安装...
StatusRollback=正在回滚更改...

; *** Errors
ErrorInternal2=内部错误：%1
ErrorFunctionFailedNoCode=%1 失败
ErrorFunctionFailed=%1 失败；代码 %2
ErrorFunctionFailedWithMessage=%1 失败；代码 %2。%n%3
ErrorExecutingProgram=无法执行文件：%n%1
ErrorRegOpenKey=打开注册表键时出错：%n%1\%2
ErrorRegCreateKey=创建注册表键时出错：%n%1\%2
ErrorRegWriteKey=写入注册表键时出错：%n%1\%2
SourceIsCorrupted=源文件已损坏
SourceDoesntExist=源文件“%1”不存在
ErrorChangingAttr=更改现有文件属性时出错：
ErrorCreatingTemp=在目标目录创建文件时出错：
ErrorReadingSource=读取源文件时出错：
ErrorCopying=复制文件时出错：
ErrorExtracting=解压文件时出错：
ErrorReplacingExistingFile=替换现有文件时出错：
ErrorRenamingTemp=在目标目录重命名文件时出错：

; *** Uninstall display name markings
UninstallDisplayNameMark=%1 (%2)
UninstallDisplayNameMarks=%1 (%2, %3)
UninstallDisplayNameMark32Bit=32 位
UninstallDisplayNameMark64Bit=64 位
UninstallDisplayNameMarkAllUsers=所有用户
UninstallDisplayNameMarkCurrentUser=当前用户

; *** Uninstaller messages
UninstallNotFound=文件“%1”不存在，无法卸载。
UninstallOpenError=无法打开文件“%1”，无法卸载。
UninstallUnsupportedVer=此版本的卸载程序无法识别卸载日志“%1”的格式，无法卸载。
UninstallUnknownEntry=卸载日志中遇到未知条目（%1）。
ConfirmUninstall=确定要卸载 %1 吗？（下一步可选择是否保留本地知识库数据）
UninstallOnlyOnWin64=此安装仅支持在 64 位 Windows 上卸载。
OnlyAdminCanUninstall=此安装仅支持由具有管理员权限的用户卸载。
UninstallStatusLabel=正在从你的计算机中移除 %1，请稍候。
UninstalledAll=已成功从你的计算机中移除 %1。
UninstalledMost=%1 卸载完成。%n%n部分项目未能自动移除，你可以手动清理。
UninstallDataCorrupted=“%1”文件已损坏，无法卸载。
WizardUninstalling=卸载状态
StatusUninstalling=正在卸载 %1...
ShutdownBlockReasonInstallingApp=正在安装 %1。
ShutdownBlockReasonUninstallingApp=正在卸载 %1。

[CustomMessages]
NameAndVersion=%1 版本 %2
AdditionalIcons=附加快捷方式：
CreateDesktopIcon=创建桌面快捷方式
UninstallProgramShortcut=卸载 YB-Distill
LaunchAfterInstall=立即启动 YB-Distill
DirNotWritableMsg=当前账户对所选安装目录没有写入权限：%1%n%nYB-Distill 需要将知识库与配置写入安装目录下的 user_data 文件夹。请改选默认用户目录，或其他有读写权限的数据盘文件夹（例如 <盘符>/YB-Distill），避免安装到受系统保护的 Program Files 目录。
AppRunningInstallMsg=检测到该目录中的 YB-Distill 正在运行（或正最小化在系统托盘中）。%n%n请先关闭 YB-Distill 窗口，或在屏幕右下角系统托盘图标上右键选择「退出」，等待完全退出后再点击「重试」。
AppRunningUninstallMsg=检测到该目录中的 YB-Distill 正在运行（或正最小化在系统托盘中）。%n%n请先关闭 YB-Distill 窗口，或在屏幕右下角系统托盘图标上右键选择「退出」，等待完全退出后再点击「重试」。
KeepUserDataQuestion=是否保留本地知识库与配置数据（user_data 文件夹）？%n%n选择「是」（推荐）：仅卸载程序本体与快捷方式，保留你的配置、采集记录与知识库，日后重装可直接继续使用。%n选择「否」：彻底清除安装目录下的 user_data 文件夹（不会影响你在设置中单独指向安装目录之外的外部知识库）。
