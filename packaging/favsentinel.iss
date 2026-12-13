; FavSentinel Windows 当前用户图形化安装脚本（Inno Setup 6）
; 由 packaging/build_windows.py 传入 AppVersion / SourceDir / OutputDir / IconFile

#ifndef AppVersion
  #define AppVersion "0.14.1"
#endif
#ifndef SourceDir
  #define SourceDir "FavSentinel-Windows-x86_64"
#endif
#ifndef OutputDir
  #define OutputDir "."
#endif
#ifndef IconFile
  #define IconFile "favsentinel.ico"
#endif

[Setup]
AppId={{8D6E4A7B-2C9F-4B5E-9A1C-6F3E8D2A1B4C}
AppName=收藏夹守望
AppVerName=收藏夹守望 {#AppVersion}
AppVersion={#AppVersion}
AppPublisher=FavSentinel
AppPublisherURL=https://github.com/qwased123/favsentinel-desktop
AppSupportURL=https://github.com/qwased123/favsentinel-desktop/issues
AppUpdatesURL=https://github.com/qwased123/favsentinel-desktop/releases
; 当前用户模式：默认装到 %LOCALAPPDATA%\Programs\FavSentinel，无需管理员 UAC 弹窗
PrivilegesRequired=lowest
DefaultDirName={autopf}\FavSentinel
DisableDirPage=no
UsePreviousAppDir=yes
DefaultGroupName=收藏夹守望
DisableProgramGroupPage=yes
DisableWelcomePage=no
WizardStyle=modern
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\FavSentinel.exe
UninstallDisplayName=收藏夹守望
OutputDir={#OutputDir}
OutputBaseFilename=FavSentinel-Windows-x86_64-Setup
Compression=lzma2/normal
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
CloseApplicationsFilter=*.exe
RestartApplications=no

[Languages]
Name: "zhcn"; MessagesFile: "compiler:Default.isl"

[Messages]
; 自包含简体中文向导文案，不依赖宿主机是否额外安装了非官方 ChineseSimplified.isl
zhcn.SetupAppTitle=安装 - 收藏夹守望
zhcn.SetupWindowTitle=安装 - %1
zhcn.UninstallAppTitle=卸载 - 收藏夹守望
zhcn.UninstallAppFullTitle=卸载 %1
zhcn.ButtonBack=< 上一步(&B)
zhcn.ButtonNext=下一步(&N) >
zhcn.ButtonInstall=安装(&I)
zhcn.ButtonOK=确定
zhcn.ButtonCancel=取消
zhcn.ButtonYes=是(&Y)
zhcn.ButtonNo=否(&N)
zhcn.ButtonFinish=完成(&F)
zhcn.ButtonBrowse=浏览(&R)...
zhcn.WizardWelcome=欢迎使用 [name] 安装向导
zhcn.WelcomeLabel1=欢迎使用 [name] 安装向导
zhcn.WelcomeLabel2=本程序将在你的计算机上安装 [name/ver]（无需管理员权限）。%n%n已内置运行环境、yt-dlp 与 FFmpeg，安装后即可直接使用。
zhcn.ClickNext=点击「下一步」继续，或点击「取消」退出安装。
zhcn.WizardSelectDir=选择安装目录
zhcn.SelectDirDesc=你想将 [name] 安装到哪里？
zhcn.SelectDirLabel3=安装程序将把 [name] 安装到以下文件夹。
zhcn.SelectDirBrowseLabel=若需安装到其他磁盘或文件夹，请点击「浏览」；确认后点击「下一步」。
zhcn.DiskSpaceGBLabel=至少需要 [gb] GB 可用磁盘空间。
zhcn.DiskSpaceMBLabel=至少需要 [mb] MB 可用磁盘空间。
zhcn.WizardSelectTasks=选择附加任务
zhcn.SelectTasksDesc=是否创建快捷方式？
zhcn.SelectTasksLabel2=选择安装 [name] 时要执行的附加任务，然后点击「下一步」。
zhcn.WizardReady=准备安装
zhcn.ReadyLabel1=安装程序已准备好将 [name] 安装到你的计算机。
zhcn.ReadyLabel2a=点击「安装」开始安装；如需修改目录或选项，请点击「上一步」。
zhcn.ReadyMemoDir=安装目录：
zhcn.ReadyMemoTasks=附加任务：
zhcn.WizardInstalling=正在安装
zhcn.InstallingLabel=正在将 [name] 安装到你的计算机，请稍候...
zhcn.WizardFinished=安装完成
zhcn.FinishedHeadingLabel=[name] 安装完成
zhcn.FinishedLabelNoIcons=安装程序已完成 [name] 的安装。
zhcn.FinishedLabel=安装程序已完成 [name] 的安装。可通过快捷方式启动程序。
zhcn.ClickFinish=点击「完成」退出安装向导。
zhcn.RunEntryShellExec=打开 %1
zhcn.WizardPreparing=正在准备安装
zhcn.PreparingDesc=正在准备安装 [name]...
zhcn.ApplicationsFound=检测到以下程序正在使用需要更新的文件，建议允许安装程序自动关闭它们。
zhcn.ApplicationsFound2=检测到以下程序正在使用需要更新的文件，建议允许安装程序自动关闭它们。
zhcn.CloseApplications=自动关闭相关程序(&A)
zhcn.DontCloseApplications=暂不关闭(&D)
zhcn.ExitSetupTitle=退出安装
zhcn.ExitSetupMessage=安装尚未完成，确定要退出吗？
zhcn.ConfirmUninstall=确定要完全卸载 %1 吗？%n%n你的收藏记录、配置与已备份的视频文件会被保留，不会被删除。
zhcn.UninstallStatusLabel=正在从你的计算机中卸载 %1，请稍候...
zhcn.UninstalledAll=已成功从你的计算机中卸载 %1。
zhcn.UninstalledMost=%1 卸载完成，部分用户生成的文件未能自动移除，可按需手动清理。

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式(&D)"; GroupDescription: "快捷方式："

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\收藏夹守望\收藏夹守望"; Filename: "{app}\FavSentinel.exe"
Name: "{autoprograms}\收藏夹守望\卸载收藏夹守望"; Filename: "{uninstallexe}"
Name: "{autodesktop}\收藏夹守望"; Filename: "{app}\FavSentinel.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\FavSentinel.exe"; Description: "立即启动 收藏夹守望"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; 卸载时清理当前用户的定时扫描计划任务（若未启用则静默忽略错误），保留用户数据与备份视频
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /TN FavSentinelScan /F"; Flags: runhidden; RunOnceId: "RemoveScheduledTask"
