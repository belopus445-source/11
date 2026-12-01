# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec: one-file console exe `MaskedLoveAI`.

Build (Windows):  pyinstaller MaskedLoveAI.spec
Build (Linux):    same command, produces a Linux binary for testing.

Bundles:
- the whole Playwright driver (node + cli.js) so `run` / `calibrate` /
  `install-browser` work from the frozen exe;
- config.example.json / selectors.example.json, which the app copies
  next to the exe on first launch (config.json / selectors.json).
The Chromium browser itself is NOT bundled (would add ~170 MB);
it is downloaded once via the `install-browser` command.
"""
from PyInstaller.utils.hooks import collect_all

pw_datas, pw_binaries, pw_hidden = collect_all("playwright")

datas = [
    ("config.example.json", "."),
    ("selectors.example.json", "."),
] + pw_datas

hiddenimports = pw_hidden + [
    "playwright.sync_api",
    "playwright._impl._driver",
]

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=pw_binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # NOTE: tkinter must stay IN — the GUI (gui.py) is built on it.
    excludes=["matplotlib", "numpy", "PIL"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="MaskedLoveAI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
