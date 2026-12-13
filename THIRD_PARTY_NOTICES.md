# 第三方组件与许可

FavSentinel 自有代码使用 MIT 许可。通过 pip 安装时，依赖由用户环境提供。Linux AppImage 与 Windows 便携包还包含独立工具、解释器、动态库和插件，分别沿用各自的许可。随包说明分别位于 Linux 产物 `usr/share/doc/favsentinel/` 与 Windows 产物 `notices/`。

## yt-dlp

- 下载时以子进程调用。上游仓库和 PyPI 包采用 Unlicense。
- Linux AppImage 使用官方 `yt-dlp_linux`，Windows 便携包使用官方 `yt-dlp.exe`。上游将 PyInstaller 打包的独立程序整体标为 GPL-3.0-or-later。分发时请核对对应版本的[许可说明](https://github.com/yt-dlp/yt-dlp#licensing)和 [THIRD_PARTY_LICENSES.txt](https://github.com/yt-dlp/yt-dlp/blob/master/THIRD_PARTY_LICENSES.txt)。

## FFmpeg

- [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg)（BSD-2-Clause）提供合并音视频轨的独立程序。
- FFmpeg 的许可取决于[实际构建选项及所链接的库](https://ffmpeg.org/legal.html)。例如，同时启用 `--enable-gpl` 和 `--enable-version3` 的构建应按 GPLv3 或更高版本核查。检查随包程序的 `ffmpeg -version` 与 `ffmpeg -L` 输出。

## PySide6 / Qt — LGPLv3 / GPLv3 / commercial

- 来源：https://www.qt.io/qt-for-python ，源码 https://code.qt.io/pyside/pyside-setup.git
- 桌面使用 PySide6-Essentials、shiboken6 和 Qt 动态库及插件。
- 打包采用 onedir 动态库布局，保留随包许可与动态库替换能力；需按实际构建版本核查许可，商标不授予。

## qrcode（Python）— BSD / pypng — MIT

- https://github.com/lincolnloop/python-qrcode （BSD-3-Clause）
- https://github.com/drj11/pypng （MIT；以实际发行元数据的许可为准）
- 用于独立桌面登录二维码生成。

## PyInstaller — GPL-2.0-or-later with bootloader exception

- https://pyinstaller.org/en/stable/license.html
- 构建工具，冻结应用包含其引导程序，适用上游的引导程序例外条款。

## Inno Setup — Inno Setup License（Windows 安装程序）

- https://jrsoftware.org/files/is/license.txt
- 用于封装 Windows 图形化一键安装程序（`FavSentinel-Windows-x86_64-Setup.exe`）。

## certifi — MPL-2.0（Windows 便携包）

- https://github.com/certifi/python-certifi
- Windows 便携包随包提供 Mozilla 根证书集合，用于在全新 Windows 环境中校验 HTTPS 证书。

## Python 与系统库

- [CPython](https://docs.python.org/3/license.html) 解释器及标准库使用 PSF 许可并包含第三方声明。
- Linux AppImage 构建脚本显式复制 XCB 的 cursor、icccm、keysyms、shape、util 库；另需检查 PyInstaller 自动收集的系统库及 AppImage 运行时。Windows 便携包需检查 PyInstaller 收集的 MSVC 运行库。

## 源码与许可说明

每次发布的安装包均随包附带组件版本清单（`VERSIONS.txt`）、上游源码入口（`SOURCES.txt`）、`yt-dlp` 版本与第三方许可文本，以及随包 `ffmpeg` 的完整构建信息（`ffmpeg-build.txt`）。对应源码可按 `SOURCES.txt` 与上述上游仓库地址按版本号获取；Qt/PySide6 采用 onedir 动态库布局以保留动态库替换能力。

---

## 本仓库

MIT License

Copyright (c) 2026 FavSentinel contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
