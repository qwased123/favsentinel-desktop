# 收藏夹守望 · FavSentinel

把你 B 站收藏夹里的视频自动备份到本地，并在**某个视频消失时**提醒你。

- 为每个收藏夹选择手动管理、定时监控或监控并备份。
- 视频被删、被转为私密，或你取消了收藏时，明确告诉你**是哪一类**，并把原视频的标题、UP 主、封面图和封面地址留证（封面在它还活着时就存下来——删稿后 B 站只剩占位图）；
- 只在状态**真的变化**时提醒。在「全部视频」中对照线上状态与本地备份，失效且没有备份的视频会高亮显示；
- 可以**认领**你以前手工备份的老目录（比如用 yt-dlp 下的那批）——只读扫描，不会动里面任何文件，于是老备份不会被重复下载一遍。

> 仅供个人备份自己收藏的内容，请勿再分发。老备份目录不受影响 —— 认领的老目录只读不写。

[更新记录](CHANGELOG.md) · [安全反馈](SECURITY.md) · [参与开发](CONTRIBUTING.md)

![桌面视频列表，使用示例数据](docs/design/favsentinel-videos-implemented.png)

上图为早期桌面界面，当前版本布局有所调整。

## 安装与启动

支持 **Linux 桌面（x86_64）** 与 **Windows（x64）**，两平台提供各自独立优化的便携安装包。使用源码需要 Python 3.10 或更高版本。Linux 定时任务使用 systemd 用户会话、桌面通知使用 `notify-send`；Windows 定时任务使用系统任务计划程序、桌面通知使用系统原生通知。

**使用安装包**　从 [Releases](https://github.com/qwased123/favsentinel-desktop/releases) 获取对应平台的安装包和同一版本的 `SHA256SUMS`（旧版安装包可能缺少下文介绍的功能）：

- **Linux（x86_64 AppImage）**：在下载目录校验并启动：

```bash
sha256sum -c --ignore-missing SHA256SUMS &&
chmod +x FavSentinel-x86_64.AppImage &&
./FavSentinel-x86_64.AppImage
```

- **Windows（x64 一键安装程序，推荐）**：下载 `FavSentinel-Windows-x86_64-Setup.exe`，双击按中文向导选择安装目录即可一键完成安装（默认装到当前用户目录 `%LOCALAPPDATA%\Programs\FavSentinel`，无需管理员权限，支持创建桌面/开始菜单快捷方式及标准卸载；如遇 SmartScreen「未知发布者」提示，点击「更多信息 → 仍要运行」）。
- **Windows（x64 便携压缩包）**：若偏好免安装，下载 `FavSentinel-Windows-x86_64.zip` 解压到固定目录，直接双击 `FavSentinel.exe` 启动（自带独立运行环境、根证书、`yt-dlp.exe` 与 `ffmpeg.exe`，无需额外安装 Python）：

```powershell
Get-FileHash FavSentinel-Windows-x86_64-Setup.exe -Algorithm SHA256
```

**从源码启动**

Linux：

```bash
git clone https://github.com/qwased123/favsentinel-desktop.git
cd favsentinel-desktop
python3 -m venv .venv                    # 首次安装
.venv/bin/python -m pip install -e '.[desktop,download]'
.venv/bin/python -m favsentinel
```

Windows（PowerShell）：

```powershell
git clone https://github.com/qwased123/favsentinel-desktop.git
cd favsentinel-desktop
py -3 -m venv .venv                      # 首次安装
.\.venv\Scripts\python.exe -m pip install -e ".[desktop,download]"
.\.venv\Scripts\python.exe -m favsentinel
```

桌面支持系统托盘时，点 **×** 会隐藏窗口，扫描和下载继续运行。点击托盘图标或再次启动应用可恢复窗口。要退出应用，右键点击托盘图标，选择「退出」。托盘不可用时，点 **×** 仍按原流程退出。

## 登录与隐私

扫码登录、扫描和下载会连接 B 站及其内容分发服务。下载时程序把登录 Cookie 写入仅当前用户可读写的临时文件，交给 yt-dlp，任务结束时清理。请只使用可信的下载器。桌面通知可能在锁屏上显示收藏信息。

| Linux 默认位置 | Windows 默认位置 | 保存内容 |
| --- | --- | --- |
| `~/.config/favsentinel/credentials.json` | `%LOCALAPPDATA%\FavSentinel\credentials.json` | 未加密的登录凭据（Linux 权限 `0600`） |
| `~/.config/favsentinel/` | `%LOCALAPPDATA%\FavSentinel\` | 配置、状态库、应用与下载日志（`logs/`）、上次任务结果和失效封面 |
| `~/.cache/favsentinel/` | `%LOCALAPPDATA%\FavSentinel\cache\` | 可重新获取的封面缓存 |
| 备份目录 | 备份目录 | 视频、下载账本和隐藏的 `.favsentinel/` 快照 |

自定义环境变量或目录时，以 `favsentinel paths` 输出为准。要移除本地登录，先关闭定时任务，等任务结束并从托盘退出，再移除凭据文件。这会保留收藏历史和视频。要撤销已泄露的会话，请同时在 B 站账号安全设置中处理。分享日志和截图前请先[脱敏](SECURITY.md)。

## 第一次使用

1. 扫码登录 B 站，选择本次要扫描的收藏夹。首次扫描只检查线上状态，无需设置下载目录。
2. 在「全部视频」里对照「线上状态」和「本地备份」。默认是图文列表，也可以切到封面网格。搜索支持标题、UP 主和 BV 号。「筛选」可以同时选「已失效」和「未备份」。
3. 点视频查看详情。正常视频可以单条备份，已有完整备份的可以直接打开目录。需要批量下载时，在「备份任务」里选收藏夹和具体视频，再确认数量。取消全部选择后无法启动下载。
4. 需要持续监控时，在单夹标题旁修改管理方式，或点侧栏「管理」批量配置。在「设置 → 定时与通知」确认系统定时任务已生效。

| 管理方式 | 定时执行的内容 |
| --- | --- |
| 仅手动管理 | 跳过该夹 |
| 仅监控 | 检查线上变化 |
| 监控并备份 | 扫描成功后补齐可下载的视频，包括历史缺口 |

上述三种模式都可手动扫描或备份。旧版只启用了备份的夹显示「旧设置 · 仅备份」，保留原有范围。连续三次确认收藏夹不存在时暂停监控和自动备份，重新选择管理方式即可恢复。

### 检查和处理变化

- **扫描**更新线上状态。「全部视频」默认扫描受监控的夹，右侧下拉可选择一次性范围。单夹页只扫描当前夹。扫描部分失败时，可单独重试失败项。
- **检查本地备份**核对磁盘上的文件。只剩下载记录时显示「待核对」，缺少分 P 或音画轨显示「不完整」。来源无法访问时保留上次记录，恢复连接后重新检查。定位已有文件时请选择文件名含对应 BV 号的媒体文件，核对所在目录的匹配结果后再关联。
- **最近变化**可按收藏夹、变化类型和未读状态筛选。桌面通知送达后仍保留未读，打开对应详情或主动标为已读后才清除。
- **取消收藏后**，先在夹内失效再移出的条目会自动归档。移出后核实仍可访问的视频也会归档。正常视频突然消失且核实后才发现失效的，保留提醒，确认后可自行归档。
- **已归档**可以查看历史和恢复显示。归档只影响这一夹的列表、统计和下载计划，保留本地文件、封面及历史记录。重新收藏到原夹后，扫描会自动恢复显示。

窗口启动时只读取本地状态和已有封面。主动浏览时可按需补取封面，联网获取和缓存清理在「设置 → 通用」中管理。

每条视频先下载到独立临时目录，核对分 P 和音画轨后移入备份目录。停止任务时，已完成的文件保留。系统定时任务独立于窗口运行，重新打开应用可查看进度并请求停止当前一轮。

**认领和补下**　认领目录保持只读。自有目录与认领目录、其他收藏夹的快照或符号链接冲突时，程序会另选带编号的目录，保留原文件。备份根目录不能设在认领目录内。

**视频怎么存放**　单 P 成品直接放在收藏夹目录。多 P 视频按视频总标题建一个子目录，每一 P 保留原文件名和分 P 编号，封面等附件也放在里面。不同视频标题相同时，目录名会附加 BV 号。标题缺失时用 BV 号代替。

```text
音乐收藏夹/
  单曲 [BV1JhHv6sE1D].mp4
  现场合集/
    开场 [BV1A7GrzKELW_p1].mp4
    返场 [BV1A7GrzKELW_p2].mp4
```

原先平铺的多 P 文件仍能被盘点，程序不会自动搬动历史文件。下载账本继续保存在收藏夹目录中。

盘点根据文件名和下载账本核对已知分 P，忽略空文件和失效链接。分离的音视频轨要在同一目录、同一分 P 内配齐。自有账本有缺口时会为仍正常的视频安排补下。仅在只读账本中登记、找不到文件的视频会提示核对，沿用原有去重规则。盘点不解码视频，无法发现文件名和账本都未记录的末尾分 P。

命令行也能用（排查、定时任务），与桌面共用同一份状态库：

```bash
.venv/bin/favsentinel                       # 打开桌面窗口（等同 desktop 子命令）
.venv/bin/favsentinel scan                  # 立刻扫一遍勾选的收藏夹
.venv/bin/favsentinel overview              # 终端里看各夹状态
.venv/bin/favsentinel changes               # 看最近的状态变化
.venv/bin/favsentinel plan                  # 哪些已备份、哪些还要下（只算勾了备份的夹）
.venv/bin/favsentinel backup                # 立刻把没备份的下下来
.venv/bin/favsentinel backup-on 1000000001  # 把某个收藏夹标为「要下载备份」
.venv/bin/favsentinel backup-off 1000000001 # 改回「只守望、不下载」
.venv/bin/favsentinel source add 1000000001 ~/旧备份/1234567890_音乐收藏夹   # 认领只读老目录
.venv/bin/favsentinel source remove 1000000001 ~/旧备份/1234567890_音乐收藏夹 # 解除认领（不动文件）
.venv/bin/favsentinel schedule              # 看常驻定时扫描的状态（下次什么时候跑）
.venv/bin/favsentinel schedule on 23:30     # 改成每天 23:30；`schedule off` 关掉
.venv/bin/favsentinel run-scheduled         # 手动跑一轮定时任务（扫描 + 补备份 + 通知）
.venv/bin/favsentinel notify-test           # 试一下桌面通知弹不弹
.venv/bin/favsentinel paths                 # 看配置文件、状态库都在哪
```

排查用：`--debug` 可放在任意位置（打印完整错误栈）；`--json` 把结果以 JSON 打到 stdout（进度改走 stderr，stdout 可整体 `| jq`）。下载前请先设好备份根目录并确保它**已经存在**（外置盘先挂上）：只有在设置页改动路径并保存时才会创建根目录，日常任务不会在未挂载的路径下自动建目录。

### 常驻定时扫描是怎么实现的

交给操作系统原生计划任务托管（不是程序里写个循环）—— 窗口关了、电脑重启了依然按时跑：

- **Linux**：使用 **systemd 用户级 timer**，在 `~/.config/systemd/user/` 下生成 `favsentinel-scan.timer` + `favsentinel-scan.service`，默认 **每天 00:00**，`Persistent=true`（错过的时点开机补一次）；
- **Windows**：使用 **Windows 任务计划程序** 注册当前用户任务 `FavSentinelScan`（无控制台窗口后台执行），默认 **每天 00:00**，错过时点开机后自动补跑；
- 每轮先扫描，再按需补下载。有变化、新备份或异常时发送通知。遇到风控会中止本轮并跳过下载。扫描失败的守望夹不会按旧名单下载。连续 3 轮明确返回收藏夹不存在时自动停止守望，断网和风控不计入次数。
- **手动任务优先**：两者靠跨平台文件锁互斥，定时扫描撞上正在跑的手动扫描/备份时，这一轮直接跳过（日志里记一行「跳过」），不排队、不打断手动任务；
- 「设置」页显示定时状态和下次触发时间。用 `favsentinel schedule` 查看上一轮结果，记录保存在配置目录的 `last_run.json`。

## 开发

依赖安装和提交前检查见[贡献指南](CONTRIBUTING.md)。

```bash
PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m unittest discover -s tests -v   # 桌面用例需 desktop 可选依赖
.venv/bin/python -m ruff check src tests packaging                                                     # 规则集见 pyproject.toml
```

```
src/favsentinel/
  api.py        B 站接口层（节流/退避/错误码都在这里）
  store.py      SQLite 状态库（唯一真相源）
  scan.py       扫描对账 + 状态机 + 导出快照
  backup.py     备份盘点：账本解析、目录扫描、来源认领、「还要下什么」的盘算
  downloader.py yt-dlp 子进程封装、cookie 桥接、下载流水
  scheduler.py  常驻定时扫描：Linux systemd 用户 timer / Windows 任务计划程序的安装与状态查询
  jobs.py       定时任务本体：扫描 → 补备份 → 通知（含互斥锁与上轮记录）
  notify.py     桌面通知（Linux `notify-send` / Windows 系统原生 Toast 通知）
  applog.py     全局应用日志轮转（`app.log`）与崩溃记录（`crash.log`）
  platform_ops.py 跨平台文件锁、子进程控制、工具名与路径隔离层
  desktop.py    PySide6 QtWidgets 桌面、单实例、后台任务、退出管理
  desktop_flows.py 桌面与手动定时共用的业务流程（认证预检、扫描/备份编排、纯格式化；无 Qt 依赖）
  desktop_pages.py 收藏夹管理、扫描选择和最近变化
  desktop_videos.py 视频视图、筛选、详情和归档
  desktop_backup.py 下载计划、进度、来源与记录
  desktop_settings.py 备份参数、定时、通知和通用设置
  desktop_tables.py 图文单元格及通用表格控件
  video_list.py 图文列表、状态列、可见行封面加载
  desktop_widgets.py 桌面组件
  theme.py      品牌色、QSS 与自绘图标
  cli.py        命令行
```

## 桌面分发

Linux 与 Windows 采用两套各自独立优化的打包脚本与 CI 流水线（通过 Actions 手动触发或推送 `v*` 标签构建，产物位于 Actions artifacts，不自动发布 Release）：

- **Linux（`.github/workflows/desktop.yml` + `packaging/build.py`）**：在 Ubuntu 22.04 构建 `FavSentinel-x86_64.AppImage`，包含 QtWidgets、Python、独立 `yt-dlp` 和 `ffmpeg`，并把 Qt xcb 平台插件靠 dlopen 现找的 `libxcb-cursor/icccm/keysyms/shape/util` 一并放进 `usr/lib`。CI 先跑离屏单测，再用 `xvfb-run` 真起窗口 10 秒做门禁。运行需要桌面 Linux 的图形驱动、X11/Wayland 会话、`libegl1`/`libopengl0`/`libxkbcommon-x11-0` 等基础系统库和 glibc ≥ 2.35；定时依赖 systemd 用户会话，通知使用 `notify-send`。
  - 本机构建：安装 `.[desktop,build]` 与 `imageio-ffmpeg`，下载上游 `yt-dlp_linux`，执行 `python packaging/build.py --output <仓库外构建目录> --ytdlp <下载器路径>`，再用 `appimagetool` 封装。系统缺 FUSE 时改用 `.AppImage --appimage-extract-and-run` 启动。
- **Windows（`.github/workflows/windows.yml` + `packaging/build_windows.py` + `packaging/favsentinel.iss`）**：在 Windows x64 同时构建**当前用户模式图形化安装程序** `FavSentinel-Windows-x86_64-Setup.exe`（基于 Inno Setup，可自选安装目录、无需管理员权限、卸载自动清理计划任务并保留用户数据）与独立便携压缩包 `FavSentinel-Windows-x86_64.zip`（含 `SHA256SUMS`）。应用使用 PyInstaller `--windowed --onedir` 生成带多尺寸图标的 `FavSentinel.exe`，随包携带 `certifi` 根证书、独立 `yt-dlp.exe`、`ffmpeg.exe` 与第三方许可说明；CI 自动执行静默安装与静默卸载冒烟测试。定时任务使用 Windows 任务计划程序，桌面通知使用系统原生 Toast。
  - 本机构建：安装 `.[desktop,build]` 与 `imageio-ffmpeg`（如需生成安装程序同时安装 Inno Setup 6），下载上游 `yt-dlp.exe`，执行 `python packaging/build_windows.py --output <仓库外构建目录> --ytdlp <yt-dlp.exe 路径> --installer`。

无论哪个平台，都请将安装包放到长期固定的位置后再启用定时任务；移动或改名后，在设置中重新保存定时配置即可更新任务路径。

不同桌面环境、显卡驱动或系统权限下若遇到启动或托盘异常，请附带脱敏后的日志摘要到 Issues 反馈。

## 许可

项目代码采用 [MIT 许可](LICENSE)。安装包内各组件的许可见[第三方声明](THIRD_PARTY_NOTICES.md)。
