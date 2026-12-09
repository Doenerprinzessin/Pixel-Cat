"""Build a single windowed PixelCat.exe with PyInstaller.

Usage:  python build.py              a local build (it can't update itself)
        python build.py --release    the public build: the installed copy updates itself from the signed
                                     release feed (what .github/workflows/release.yml builds)
Output: dist/PixelCat.exe        the app (portable: just run it; config.json next to it customises it)
        dist/PixelCat-Setup.exe  the same exe under a Setup name: it installs Pixel Cat for the
                                 current user (Start menu, Settings -> Apps, no admin rights)
Both carry pixelcat.__version__ as their Windows file and product version.

The icon is rendered from the procedural sprite at build time, so the project
still contains no binary asset files.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"


ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
# Packages PyInstaller must take whole: their modules are imported by name at run time, so its import scan misses them.
COLLECT = (
    "copilot",                     # GitHub's Copilot SDK (imported lazily, on first use)
    "pixelcat.adapters.windows",   # the Windows adapter loads its modules with importlib (platform.py, _Lazy)
)


def make_icon() -> Path | None:
    """Write build/pixelcat.ico with one crisp PNG image per Windows icon size."""
    import struct

    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QGuiApplication

    sys.path.insert(0, str(ROOT))
    from pixelcat.sprites.library import SpriteLibrary

    _app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    BUILD.mkdir(exist_ok=True)
    lib = SpriteLibrary("charcoal")
    blobs = []
    for size in ICON_SIZES:
        data = QByteArray()
        buf = QBuffer(data)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        lib.icon_image(size).save(buf, "PNG")
        buf.close()
        blobs.append((size, bytes(data)))
    header = struct.pack("<HHH", 0, 1, len(blobs))            # ICONDIR: reserved, type=icon, count
    offset = 6 + 16 * len(blobs)
    entries, payload = b"", b""
    for size, png in blobs:                                     # ICONDIRENTRY per image (0 means 256)
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(png), offset)
        payload += png
        offset += len(png)
    out = BUILD / "pixelcat.ico"
    out.write_bytes(header + entries + payload)
    lib.icon_image(256).save(str(BUILD / "pixelcat_256.png"))
    return out


def version_resource(version: str) -> str:
    """PyInstaller's --version-file text: the exe's version in Explorer (and what the release workflow checks)."""
    nums = tuple(int(p) for p in version.split("."))
    four = (nums + (0, 0, 0, 0))[:4]
    strings = {"CompanyName": "Pixel Cat", "FileDescription": "Pixel Cat", "FileVersion": version,
               "InternalName": "PixelCat", "OriginalFilename": "PixelCat.exe", "ProductName": "Pixel Cat",
               "ProductVersion": version}
    table = ",\n          ".join(f"StringStruct({k!r}, {v!r})" for k, v in strings.items())
    return f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={four}, prodvers={four}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1,
                    subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
          {table}])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""


def build_info(version: str, release: bool) -> dict[str, str] | None:
    """build_info.json inside the exe (pixelcat/updates/buildinfo.py): the release channel turns the self-update on."""
    return {"channel": "release", "version": version} if release else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--release", action="store_true", help="the public build (it updates itself once installed)")
    args = ap.parse_args(argv)
    sys.path.insert(0, str(ROOT))
    from pixelcat import __version__

    if not re.fullmatch(r"\d+(\.\d+){1,3}", __version__):
        print(f"bad pixelcat.__version__ {__version__!r}: use numbers separated by dots, e.g. 1.2.0")
        return 2
    BUILD.mkdir(exist_ok=True)
    version_file = BUILD / "version_info.txt"
    version_file.write_text(version_resource(__version__), encoding="utf-8")
    info_file = BUILD / "build_info.json"
    info = build_info(__version__, args.release)
    info_file.unlink(missing_ok=True)
    if info is not None:
        info_file.write_text(json.dumps(info, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    icon = None
    try:
        icon = make_icon()
    except Exception as exc:  # noqa: BLE001
        print(f"icon generation skipped: {exc}")
    # Build into a staging folder, then swap the finished exe into dist\ in one step: if
    # Explorer looks at a half-written exe, it caches that file's generic icon.
    staging = BUILD / "dist_staging"
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "PixelCat", "--add-data", f"{ROOT / 'config.json'}{os.pathsep}.",
        "--exclude-module", "tkinter", "--exclude-module", "numpy", "--distpath", str(staging),
        *[arg for pkg in COLLECT for arg in ("--collect-submodules", pkg)],
        "--version-file", str(version_file),
    ]
    if info is not None:
        cmd += ["--add-data", f"{info_file}{os.pathsep}."]
    if icon is not None:
        cmd += ["--icon", str(icon)]
    cmd.append(str(ROOT / "main.py"))
    print(" ".join(cmd))
    rc = subprocess.call(cmd, cwd=ROOT)
    if rc == 0:
        dist = ROOT / "dist"
        dist.mkdir(exist_ok=True)
        target = dist / "PixelCat.exe"
        try:
            os.replace(staging / "PixelCat.exe", target)
        except PermissionError:
            print(f"{target} is in use - quit Pixel Cat and run the build again")
            return 1
        shutil.copy2(ROOT / "config.json", dist / "config.json")
        refresh_shell_icon(target)
        print("built:", target)
        setup = dist / "PixelCat-Setup.exe"     # same program; the name makes it the installer
        tmp = dist / "PixelCat-Setup.tmp"
        shutil.copyfile(target, tmp)
        os.replace(tmp, setup)
        refresh_shell_icon(setup)
        print("built:", setup)
    return rc


def refresh_shell_icon(path: Path) -> None:
    """Tell Explorer the exe changed so it re-reads its icon instead of a cached one."""
    try:
        import ctypes

        shell32 = ctypes.windll.shell32
        shell32.SHChangeNotify.argtypes = [ctypes.c_long, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
        shell32.SHChangeNotify.restype = None
        buf = ctypes.create_unicode_buffer(str(path))
        shell32.SHChangeNotify(0x00002000, 0x0005, ctypes.cast(buf, ctypes.c_void_p), None)  # UPDATEITEM, PATHW
        shell32.SHChangeNotify(0x08000000, 0x0000, None, None)                              # ASSOCCHANGED
    except Exception as exc:  # noqa: BLE001
        print(f"(could not refresh Explorer's icon cache: {exc})")


if __name__ == "__main__":
    raise SystemExit(main())
