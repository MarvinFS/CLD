# -*- mode: python ; coding: utf-8 -*-
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata

# Resolve Tcl/Tk directories dynamically from the base Python installation.
_tcl_root = Path(sys.base_prefix) / 'tcl'
if not (_tcl_root / 'tcl8.6').exists():
    _tcl_root = Path('C:/Program Files/Python312/tcl')
tcltk_datas = []
for _sub in ('tcl8.6', 'tk8.6'):
    _p = _tcl_root / _sub
    if _p.exists():
        tcltk_datas.append((str(_p), f'tcl/{_sub}'))

# Collect transcribe-cpp native provider DLLs + entry-point metadata.
tcpp_binaries = collect_dynamic_libs('transcribe_cpp_native')
tcpp_datas = (
    collect_data_files('transcribe_cpp_native')
    + copy_metadata('transcribe-cpp')
    + copy_metadata('transcribe-cpp-native')
)

a = Analysis(
    ['src\\cld\\cli.py'],
    pathex=[],
    binaries=tcpp_binaries,
    datas=[
        ('sounds', 'sounds'),
        ('src/cld/assets/silero-vad-v6.2-F32.gguf', 'cld/assets'),
        ('cld_icon.png', '.'),
        ('mic_256.png', '.'),
        *tcltk_datas,
        ('.venv/Lib/site-packages/_sounddevice_data', '_sounddevice_data'),
        *tcpp_datas,
    ],
    hiddenimports=['transcribe_cpp', 'transcribe_cpp_native'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=['pyi_rth_numpy.py', 'pyi_rth_tcltk.py'],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='CLD',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # Keep UPX off in PyInstaller so CLD.exe stays uncompressed (CFG/GUARD_CF)
    # and compress_upx.ps1 is the single compression path for safe DLLs only.
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['cld_icon.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    # UPX must NOT touch transcribe.cpp / ggml-vulkan binaries (ggml-vulkan.dll
    # embeds precompiled SPIR-V shader blobs that crash if rewritten by UPX).
    upx_exclude=[
        'transcribe.dll',
        'ggml.dll',
        'ggml-base.dll',
        'ggml-vulkan.dll',
        'ggml-cpu-alderlake.dll',
        'ggml-cpu-cannonlake.dll',
        'ggml-cpu-cascadelake.dll',
        'ggml-cpu-haswell.dll',
        'ggml-cpu-icelake.dll',
        'ggml-cpu-sandybridge.dll',
        'ggml-cpu-skylakex.dll',
        'ggml-cpu-sse42.dll',
        'ggml-cpu-x64.dll',
        'vulkan-1.dll',
    ],
    name='CLD',
)
