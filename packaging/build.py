"""Build a portable AppDir. Requires desktop/build extras and imageio-ffmpeg.
All generated files go under --output, never into the source checkout.
"""
from pathlib import Path
import argparse
import shutil
import subprocess
import sys
import sysconfig

ROOT = Path(__file__).resolve().parent.parent


def install_icon(appdir: Path) -> None:
    """Ship the SVG and a PNG so appimagetool can populate .DirIcon."""
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    source = ROOT / 'packaging/favsentinel.svg'
    renderer = QSvgRenderer(str(source))
    if not renderer.isValid():
        raise ValueError(f'Invalid application icon: {source}')
    image = QImage(256, 256, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    with QPainter(image) as painter:
        renderer.render(painter)
    if not image.save(str(appdir / 'favsentinel.png')):
        raise OSError('Unable to write AppImage icon')
    shutil.copy2(source, appdir / source.name)


def install_system_notices(notices: Path) -> None:
    """Collect license texts from the Ubuntu build host or Arch equivalent."""
    licenses = notices / 'licenses'
    licenses.mkdir(parents=True, exist_ok=True)

    def copy_first(name, *sources):
        for source in sources:
            if source.is_file():
                shutil.copyfile(source, licenses / name)
                return
        raise SystemExit(f'Missing license for {name}: {sources}')

    arch = Path('/usr/share/licenses')
    copy_first('GPL-3.0.txt', Path('/usr/share/common-licenses/GPL-3'),
               arch / 'spdx/GPL-3.0-only.txt')
    copy_first('Python.txt', Path(sysconfig.get_path('stdlib')) / 'LICENSE.txt',
               Path(sys.base_prefix) / 'LICENSE.txt', Path(sys.base_prefix) / 'LICENSE',
               Path(f'/usr/share/doc/python{sys.version_info.major}.{sys.version_info.minor}/copyright'))
    for deb, package in (
        ('libxcb-cursor0', 'xcb-util-cursor'), ('libxcb-icccm4', 'xcb-util-wm'),
        ('libxcb-keysyms1', 'xcb-util-keysyms'), ('libxcb-shape0', 'libxcb'),
        ('libxcb-util1', 'xcb-util'),
    ):
        copy_first(f'{deb}.txt', Path('/usr/share/doc') / deb / 'copyright',
                   arch / package / 'COPYING', arch / package / 'LICENSE')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--ytdlp', required=True, type=Path, help='Linux standalone yt-dlp binary')
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean',
        '--name', 'favsentinel', '--onedir', '--paths', str(ROOT / 'src'),
        '--collect-data', 'favsentinel', '--hidden-import', 'qrcode.image.pure',
        '--exclude-module', 'yt_dlp',
        # 桌面端只用 Widgets：QML/Quick/Sql/Pdf/Multimedia 明显用不到，别把几十 MB 塞进包里
        *(arg for module in ('PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.QtSql',
                             'PySide6.QtPdf', 'PySide6.QtMultimedia')
          for arg in ('--exclude-module', module)),
        '--distpath', str(output / 'dist'), '--workpath', str(output / 'work'),
        '--specpath', str(output / 'spec'), str(ROOT / 'packaging/entrypoint.py'),
    ], check=True)
    appdir = output / 'FavSentinel.AppDir'
    bindir = appdir / 'usr/bin'
    shutil.copytree(output / 'dist/favsentinel', bindir, dirs_exist_ok=True)
    tools = bindir / 'tools'
    tools.mkdir(exist_ok=True)
    shutil.copy2(args.ytdlp, tools / 'yt-dlp')
    import imageio_ffmpeg
    shutil.copy2(imageio_ffmpeg.get_ffmpeg_exe(), tools / 'ffmpeg')
    for name in ('ffmpeg', 'yt-dlp'):
        (tools / name).chmod(0o755)
    (appdir / 'AppRun').write_text(
        '#!/bin/sh\n'
        'HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n'
        '# 随包的 xcb 库优先（Qt 平台插件是 dlopen 现找，PyInstaller 不收）\n'
        'LD_LIBRARY_PATH="$HERE/usr/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"\n'
        'export LD_LIBRARY_PATH\n'
        'exec "$HERE/usr/bin/favsentinel" "$@"\n'
    )
    (appdir / 'AppRun').chmod(0o755)
    (appdir / 'favsentinel.desktop').write_text('[Desktop Entry]\nType=Application\nName=收藏夹守望\nComment=B站收藏夹备份与失效守望\nExec=favsentinel\nIcon=favsentinel\nTerminal=false\nCategories=Utility;\nStartupWMClass=favsentinel\n')
    install_icon(appdir)
    # Qt 的 xcb 平台插件用 dlopen 现找这几个库，PyInstaller 抓不到；
    # 缺了双击就报 could not load the Qt platform plugin "xcb"。从构建机复制进 usr/lib。
    libdir = appdir / 'usr/lib'
    libdir.mkdir(parents=True, exist_ok=True)
    missing = []
    for soname in ('libxcb-cursor.so.0', 'libxcb-icccm.so.4', 'libxcb-keysyms.so.1',
                   'libxcb-shape.so.0', 'libxcb-util.so.1'):
        for base in ('/usr/lib/x86_64-linux-gnu', '/usr/lib64', '/usr/lib'):
            candidate = Path(base) / soname
            if candidate.exists():
                shutil.copy2(candidate, libdir / soname)
                break
        else:
            missing.append(soname)
    if missing:
        # 静默跳过的后果是产出一个「双击报 could not load the Qt platform plugin」的包；
        # 构建机上先装齐：apt install libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxcb-shape0 libxcb-util1
        raise SystemExit(f"缺少 Qt xcb 运行库：{', '.join(missing)}（先装 libxcb-* 开发/运行包）")
    notices = appdir / 'usr/share/doc/favsentinel'
    notices.mkdir(parents=True, exist_ok=True)
    for filename in ('LICENSE', 'THIRD_PARTY_NOTICES.md', 'README.md'):
        if (ROOT / filename).exists():
            shutil.copy2(ROOT / filename, notices / filename)
            (notices / filename).chmod(0o644)
    # Qt/PySide license texts must travel with the binaries.
    # PySide6-Essentials 的 wheel 里没有 licenses 目录（实测 6.12 无任何许可文件），
    # 所以仓库 packaging/licenses/ 兜底（LGPL-3.0 全文，取自 gnu.org）。
    import PySide6
    qt = Path(PySide6.__file__).parent
    for source in (qt / 'Qt/licenses', qt / 'licenses'):
        if source.is_dir():
            shutil.copytree(source, notices / source.name, dirs_exist_ok=True)
    local = ROOT / 'packaging/licenses'
    if local.is_dir():
        shutil.copytree(local, notices / 'licenses', dirs_exist_ok=True)
    from importlib.metadata import distribution
    install_system_notices(notices)
    versions = [f'Python {sys.version.split()[0]}']
    for name in ('PySide6-Essentials', 'shiboken6', 'qrcode', 'pypng', 'imageio-ffmpeg', 'PyInstaller'):
        dist = distribution(name)
        versions.append(f'{name} {dist.version}')
        if name == 'pypng':
            # The wheel embeds the MIT notice in png.py and has no LICENSE file.
            import png
            lines = Path(png.__file__).read_text(encoding='utf-8').splitlines()
            header = []
            for line in lines:
                if line.strip() and not line.startswith('#'):
                    break
                header.append(line)
            notice = '\n'.join(header)
            if 'Permission is hereby granted' not in notice or 'SOFTWARE.' not in notice:
                raise SystemExit('Check the pypng license header before redistribution')
            (notices / 'licenses/pypng.txt').write_text(notice + '\n', encoding='utf-8')
        for entry in dist.files or []:
            relative = str(entry)
            if any(word in relative.lower() for word in ('license', 'copying')):
                source = Path(dist.locate_file(entry))
                if source.is_file():
                    target = notices / name / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
    (notices / 'VERSIONS.txt').write_text('\n'.join(versions) + '\n', encoding='utf-8')
    (notices / 'SOURCES.txt').write_text(
        'FavSentinel: https://github.com/qwased123/favsentinel-desktop\n'
        'Qt/PySide: https://code.qt.io/pyside/pyside-setup.git\n'
        'yt-dlp: https://github.com/yt-dlp/yt-dlp (exact bundled version in yt-dlp-version.txt)\n'
        'ffmpeg: https://github.com/imageio/imageio-ffmpeg ; https://ffmpeg.org/download.html (build info in ffmpeg-build.txt)\n'
        'See VERSIONS.txt, THIRD_PARTY_NOTICES.md, and licenses/ for bundled component versions and licenses.\n',
        encoding='utf-8',
    )
    for document in notices.rglob('*'):
        if document.is_file() and not document.is_symlink():
            document.chmod(0o644)
    print(appdir)


if __name__ == '__main__':
    main()
