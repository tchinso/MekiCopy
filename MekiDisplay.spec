# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from build_runtime_data import qt_license_data, ssl_runtime_data, without_windows_icu

datas = [("MekiCopy.ico", ".")] if Path("MekiCopy.ico").exists() else []
datas += ssl_runtime_data() + qt_license_data()
common = dict(
    pathex=[], binaries=[], datas=datas,
    hookspath=[],
    hooksconfig={}, runtime_hooks=[], excludes=["PyQt5", "PyQt6", "PySide2", "tkinter"],
    noarchive=False, optimize=0,
)

overlayer = Analysis(
    ["meki_bootstrap.py"],
    hiddenimports=["meki_overlayer"],
    **common,
)
script = Analysis(
    ["meki_bootstrap.py"],
    hiddenimports=["meki_script"],
    **common,
)
overlayer2 = Analysis(
    ["meki_bootstrap.py"],
    hiddenimports=["meki_overlayer2"],
    **common,
)
overlayer.binaries = without_windows_icu(overlayer.binaries)
script.binaries = without_windows_icu(script.binaries)
overlayer2.binaries = without_windows_icu(overlayer2.binaries)
MERGE(
    (overlayer, "MekiOverlayer", "MekiOverlayer"),
    (script, "MekiScript", "MekiScript"),
    (overlayer2, "MekiOverlayer2", "MekiOverlayer2"),
)

overlayer_pyz = PYZ(overlayer.pure)
script_pyz = PYZ(script.pure)
overlayer2_pyz = PYZ(overlayer2.pure)
overlayer_exe = EXE(
    overlayer_pyz, overlayer.scripts, [], exclude_binaries=True, name="MekiOverlayer",
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False, console=False,
    disable_windowed_traceback=False, argv_emulation=False, target_arch=None,
    codesign_identity=None, entitlements_file=None, icon="MekiCopy.ico",
)
script_exe = EXE(
    script_pyz, script.scripts, [], exclude_binaries=True, name="MekiScript",
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False, console=False,
    disable_windowed_traceback=False, argv_emulation=False, target_arch=None,
    codesign_identity=None, entitlements_file=None, icon="MekiCopy.ico",
)
overlayer2_exe = EXE(
    overlayer2_pyz, overlayer2.scripts, [], exclude_binaries=True, name="MekiOverlayer2",
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False, console=False,
    disable_windowed_traceback=False, argv_emulation=False, target_arch=None,
    codesign_identity=None, entitlements_file=None, icon="MekiCopy.ico",
)

coll = COLLECT(
    overlayer_exe, script_exe, overlayer2_exe,
    overlayer.binaries, overlayer.datas, script.binaries, script.datas,
    overlayer2.binaries, overlayer2.datas,
    strip=False, upx=False, upx_exclude=[], name="MekiDisplay",
)
