# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for FFXV_Ani_Converter.exe (--onefile --windowed)."""

from pathlib import Path

BASE_DIR = Path(SPECPATH).resolve()

a = Analysis(
    [str(BASE_DIR / "standalone_ani_gui.py")],
    pathex=[str(BASE_DIR)],
    binaries=[],
    datas=[],
    hiddenimports=[
        "assets",
        "assets.ani_cross_build",
        "assets.gmdl_to_gltf",
        "assets.license_guardrails",
        "assets.msgpack_lite",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "numpy",
        "scipy",
        "pandas",
        "matplotlib",
        "PIL",
        "PyQt5",
        "PyQt6",
        "PySide6",
        "IPython",
        "jupyter",
        "pytest",
        "sqlite3",
        "unittest",
        "pydoc",
        "doctest",
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="FFXV_Ani_Converter",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
