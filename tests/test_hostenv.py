"""冻结打包后给宿主子进程的环境：不能把随包库路径带出去。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from favsentinel import hostenv


@unittest.skipIf(sys.platform == "win32", "LD_LIBRARY_PATH 隔离仅适用于 Linux")
class HostEnvTests(unittest.TestCase):
    def test_非冻结态原样保留(self):
        with patch.dict(os.environ, {"LD_LIBRARY_PATH": "/opt/x:/usr/lib"}, clear=False):
            self.assertEqual(hostenv.host_env()["LD_LIBRARY_PATH"], "/opt/x:/usr/lib")

    def test_冻结态用原始值并滤掉_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "_internal"
            appdir = Path(directory) / "AppDir"
            with patch.object(sys, "frozen", True, create=True), \
                 patch.object(sys, "_MEIPASS", str(bundle), create=True), \
                 patch.dict(
                     os.environ,
                     {
                         "LD_LIBRARY_PATH": f"{bundle}:/opt/x:{appdir}/usr/lib:/usr/lib",
                         "LD_LIBRARY_PATH_ORIG": f"{bundle}:/opt/x:/usr/lib",
                         "APPDIR": str(appdir),
                     },
                     clear=False,
                 ):
                self.assertEqual(hostenv.host_env()["LD_LIBRARY_PATH"], "/opt/x:/usr/lib")

    def test_没有原始值时滤掉_appdir_usr_lib(self):
        with tempfile.TemporaryDirectory() as directory:
            appdir = Path(directory) / "AppDir"
            with patch.object(sys, "frozen", True, create=True), \
                 patch.dict(
                     os.environ,
                     {"LD_LIBRARY_PATH": f"{appdir}/usr/lib:/usr/lib", "APPDIR": str(appdir)},
                     clear=False,
                 ):
                os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
                self.assertEqual(hostenv.host_env()["LD_LIBRARY_PATH"], "/usr/lib")

    def test_没有appdir时按exe位置推导usr_lib(self):
        with tempfile.TemporaryDirectory() as directory:
            appdir = Path(directory) / "AppDir"
            exe = appdir / "usr" / "bin" / "favsentinel"
            exe.parent.mkdir(parents=True)
            (appdir / "usr" / "lib").mkdir(parents=True)
            with patch.object(sys, "frozen", True, create=True), \
                 patch.object(sys, "executable", str(exe)), \
                 patch.dict(
                     os.environ,
                     {"LD_LIBRARY_PATH": f"{appdir}/usr/lib:/opt/x", "APPDIR": ""},
                     clear=False,
                 ):
                os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
                self.assertEqual(hostenv.host_env()["LD_LIBRARY_PATH"], "/opt/x")

    def test_全是随包路径时删掉变量(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "_internal"
            with patch.object(sys, "frozen", True, create=True), \
                 patch.object(sys, "_MEIPASS", str(bundle), create=True), \
                 patch.dict(os.environ, {"LD_LIBRARY_PATH": str(bundle)}, clear=False):
                os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
                self.assertNotIn("LD_LIBRARY_PATH", hostenv.host_env())


if __name__ == "__main__":
    unittest.main()
