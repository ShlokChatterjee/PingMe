# PyInstaller spec: a one-folder, windowed build of PingMe (dist/PingMe/PingMe.exe).
#
#   pip install -e ".[build]"
#   pyinstaller packaging/pingme.spec --noconfirm
#
# Everything PingMe reads at run time is listed in DATAS, at the same place inside the
# bundle as in the source tree, so the code's Path(__file__)-relative lookups work
# unchanged. Run `dist/PingMe/PingMe.exe selfcheck --report check.txt` after a build.

import sys
from pathlib import Path

from PIL import Image
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).parent  # noqa: F821 - defined by PyInstaller
PKG = ROOT / "pingme"
BUILD = Path(workpath)  # noqa: F821 - defined by PyInstaller
sys.path.insert(0, str(ROOT))
from pingme import __version__  # noqa: E402

# -- files PingMe reads at run time --------------------------------------------------

DATAS = [
    (str(PKG / "sources" / "selectors.yaml"), "pingme/sources"),
    (str(PKG / "intelligence" / "prompts" / "*.md"), "pingme/intelligence/prompts"),
    (str(PKG / "delivery" / "templates" / "*.html"), "pingme/delivery/templates"),
    (str(PKG / "ui" / "templates" / "*.html"), "pingme/ui/templates"),
    (str(PKG / "ui" / "templates" / "setup" / "*.html"), "pingme/ui/templates/setup"),
    (str(PKG / "ui" / "static" / "*"), "pingme/ui/static"),  # includes icon.png
]
# Playwright's driver (node.exe and its JS package) drives the installed Edge or Chrome.
DATAS += collect_data_files("playwright", excludes=["**/__pycache__"])
# desktop-notifier loads its default icon from a resources package.
DATAS += collect_data_files("desktop_notifier")
# keyring finds its backends through package metadata (entry points).
DATAS += copy_metadata("keyring")

HIDDEN = [
    *collect_submodules("pingme"),  # many modules are imported inside functions
    *collect_submodules("keyring.backends"),
    *collect_submodules("uvicorn"),
    *collect_submodules("desktop_notifier"),
    "pystray._win32",
    "webview.platforms.winforms",
]

# -- the exe's icon and version, shown by Explorer, SmartScreen and the installer ----

BUILD.mkdir(parents=True, exist_ok=True)
ICON = BUILD / "pingme.ico"
Image.open(PKG / "ui" / "static" / "icon.png").save(
    ICON, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
)

VERSION_FILE = BUILD / "version_info.txt"
numbers = tuple(int(part) for part in __version__.split(".")) + (0,)
VERSION_FILE.write_text(
    f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'PingMe'),
      StringStruct('FileDescription', 'PingMe'),
      StringStruct('FileVersion', '{__version__}'),
      StringStruct('InternalName', 'PingMe'),
      StringStruct('OriginalFilename', 'PingMe.exe'),
      StringStruct('ProductName', 'PingMe'),
      StringStruct('ProductVersion', '{__version__}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""",
    encoding="utf-8",
)

# -- the build ---------------------------------------------------------------------

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "pingme_app.py")],
    pathex=[str(ROOT)],
    datas=DATAS,
    hiddenimports=HIDDEN,
    excludes=["pytest", "ruff", "tkinter", "tests"],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PingMe",
    console=False,  # a tray app: no console window
    icon=str(ICON),
    version=str(VERSION_FILE),
    upx=False,
)
coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    name="PingMe",
    upx=False,
)
