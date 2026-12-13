"""Build a Windows x86_64 portable package (FavSentinel.exe + tools + notices).

Designed exclusively for Windows hosts; Linux AppImage builds stay in packaging/build.py.
Requires desktop/build extras and imageio-ffmpeg. All outputs go under --output.
"""

from __future__ import annotations

import argparse
import hashlib
from importlib.metadata import distribution
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import sysconfig
import zipfile

ROOT = Path(__file__).resolve().parent.parent


def build_ico(svg_path: Path, ico_path: Path, sizes: tuple[int, ...] = (16, 32, 48, 64, 128, 256)) -> None:
    """Render packaging/favsentinel.svg into a multi-size PNG-in-ICO file without Pillow."""
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    renderer = QSvgRenderer(str(svg_path))
    if not renderer.isValid():
        raise ValueError(f"Invalid application icon: {svg_path}")

    frames: list[tuple[int, bytes]] = []
    for size in sizes:
        image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        painter = QPainter(image)
        try:
            renderer.render(painter)
        finally:
            painter.end()
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(buf, "PNG"):
            raise OSError(f"Unable to encode {size}px PNG frame for ICO")
        frames.append((size, bytes(buf.data())))

    # ICONDIR: reserved(0), type(1=ICO), count
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    entries = []
    blobs = []
    for size, png_data in frames:
        dim = 0 if size >= 256 else size
        entries.append(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_data), offset))
        blobs.append(png_data)
        offset += len(png_data)

    ico_path.parent.mkdir(parents=True, exist_ok=True)
    ico_path.write_bytes(header + b"".join(entries) + b"".join(blobs))


def _collect_notices(bundle_dir: Path, ytdlp_license: Path | None) -> None:
    notices = bundle_dir / "notices"
    licenses = notices / "licenses"
    licenses.mkdir(parents=True, exist_ok=True)

    for filename in ("LICENSE", "THIRD_PARTY_NOTICES.md", "README.md"):
        src = ROOT / filename
        if src.is_file():
            shutil.copy2(src, notices / filename)

    for candidate in (
        Path(sysconfig.get_path("stdlib")) / "LICENSE.txt",
        Path(sys.base_prefix) / "LICENSE.txt",
        Path(sys.base_prefix) / "LICENSE",
    ):
        if candidate.is_file():
            shutil.copy2(candidate, licenses / "Python.txt")
            break

    if ytdlp_license and ytdlp_license.is_file():
        shutil.copy2(ytdlp_license, licenses / "yt-dlp-licenses.txt")

    import PySide6

    qt = Path(PySide6.__file__).parent
    for source in (qt / "Qt/licenses", qt / "licenses"):
        if source.is_dir():
            shutil.copytree(source, notices / source.name, dirs_exist_ok=True)

    local = ROOT / "packaging/licenses"
    if local.is_dir():
        shutil.copytree(local, licenses, dirs_exist_ok=True)

    versions = [f"Python {sys.version.split()[0]}"]
    for name in ("PySide6-Essentials", "shiboken6", "qrcode", "pypng", "certifi", "imageio-ffmpeg", "PyInstaller"):
        dist = distribution(name)
        versions.append(f"{name} {dist.version}")
        if name == "pypng":
            import png

            lines = Path(png.__file__).read_text(encoding="utf-8").splitlines()
            header = []
            for line in lines:
                if line.strip() and not line.startswith("#"):
                    break
                header.append(line)
            notice = "\n".join(header)
            if "Permission is hereby granted" not in notice or "SOFTWARE." not in notice:
                raise SystemExit("Check the pypng license header before redistribution")
            (licenses / "pypng.txt").write_text(notice + "\n", encoding="utf-8")
        for entry in dist.files or []:
            relative = str(entry)
            if any(word in relative.lower() for word in ("license", "copying")):
                source = Path(dist.locate_file(entry))
                if source.is_file():
                    target = notices / name / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)

    (notices / "VERSIONS.txt").write_text("\n".join(versions) + "\n", encoding="utf-8")
    (notices / "SOURCES.txt").write_text(
        "FavSentinel: https://github.com/qwased123/favsentinel-desktop\n"
        "Qt/PySide: https://code.qt.io/pyside/pyside-setup.git\n"
        "yt-dlp: https://github.com/yt-dlp/yt-dlp (exact bundled version in yt-dlp-version.txt)\n"
        "ffmpeg: https://github.com/imageio/imageio-ffmpeg ; https://ffmpeg.org/download.html (build info in ffmpeg-build.txt)\n"
        "certifi: https://github.com/certifi/python-certifi\n"
        "See VERSIONS.txt, THIRD_PARTY_NOTICES.md, and licenses/ for bundled component versions and licenses.\n",
        encoding="utf-8",
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _zip_dir(source_dir: Path, zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(source_dir.rglob("*")):
            if file_path.is_file():
                arcname = Path(source_dir.name) / file_path.relative_to(source_dir)
                zf.write(file_path, arcname.as_posix())


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("build_windows.py 需在 Windows 环境执行（Linux 打包请使用 packaging/build.py）")

    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--ytdlp", required=True, type=Path, help="Windows standalone yt-dlp.exe binary")
    parser.add_argument("--ytdlp-license", type=Path, default=None, help="Optional yt-dlp license file")
    parser.add_argument("--no-zip", action="store_true", help="Skip creating FavSentinel-Windows-x86_64.zip")
    args = parser.parse_args()

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)

    ico_path = output / "favsentinel.ico"
    build_ico(ROOT / "packaging/favsentinel.svg", ico_path)

    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--windowed",
            "--onedir",
            "--name",
            "FavSentinel",
            "--icon",
            str(ico_path),
            "--paths",
            str(ROOT / "src"),
            "--collect-data",
            "favsentinel",
            "--collect-data",
            "certifi",
            "--hidden-import",
            "qrcode.image.pure",
            "--exclude-module",
            "yt_dlp",
            *(
                arg
                for module in (
                    "PySide6.QtQml",
                    "PySide6.QtQuick",
                    "PySide6.QtSql",
                    "PySide6.QtPdf",
                    "PySide6.QtMultimedia",
                )
                for arg in ("--exclude-module", module)
            ),
            "--distpath",
            str(output / "dist"),
            "--workpath",
            str(output / "work"),
            "--specpath",
            str(output / "spec"),
            str(ROOT / "packaging/entrypoint.py"),
        ],
        check=True,
    )

    bundle = output / "FavSentinel-Windows-x86_64"
    if bundle.exists():
        shutil.rmtree(bundle)
    shutil.copytree(output / "dist/FavSentinel", bundle)

    tools = bundle / "tools"
    tools.mkdir(exist_ok=True)
    shutil.copy2(args.ytdlp, tools / "yt-dlp.exe")
    import imageio_ffmpeg

    shutil.copy2(imageio_ffmpeg.get_ffmpeg_exe(), tools / "ffmpeg.exe")

    _collect_notices(bundle, args.ytdlp_license)

    if not args.no_zip:
        zip_path = output / "FavSentinel-Windows-x86_64.zip"
        _zip_dir(bundle, zip_path)
        digest = _sha256_file(zip_path)
        (output / "SHA256SUMS").write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
        print(zip_path)
    else:
        print(bundle)


if __name__ == "__main__":
    main()
