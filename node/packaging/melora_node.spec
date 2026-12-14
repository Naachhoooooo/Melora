# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform PyInstaller spec for building the Melora Node Tkinter desktop product."""

import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent
SRC = ROOT / "src"

hiddenimports = (
    collect_submodules("melora_node")
    + collect_submodules("keyring.backends")
    + [
        "melora_node.updater",
        "melora_node.gui.app",
        "melora_node.gui.bridge",
        "melora_node.gui.dialogs",
        "melora_node.gui.theme",
        "melora_node.engine.models",
        "melora_node.engine.sync_pipeline",
        "melora_node.engine.job_handlers",
        "melora_node.engine.topics",
        "melora_node.engine.providers",
        "melora_node.engine.providers.base",
        "yt_dlp",
        "yt_dlp.extractor",
        "yt_dlp.extractor._extractors",
        "yt_dlp.extractor.common",
        "yt_dlp.extractor.youtube",
        "yt_dlp.extractor.generic",
        "ytmusicapi",
        "mutagen.mp4",
        "mutagen.flac",
        "rapidfuzz",
        "h2",
    ]
)

a = Analysis(
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "textual", "rich"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MeloraNode",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MeloraNode",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="MeloraNode.app",
        icon=None,
        bundle_identifier="dev.melora.node",
    )
