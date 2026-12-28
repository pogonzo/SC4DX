# sc_haptic.spec — SC 4DX (PyInstaller)
# Copyright (C) PoG DoW — GNU GPL v3 ou ultérieure
# Usage : pyinstaller sc_haptic.spec --noconfirm --clean
#
# Aucun chemin personnel : la DLL iCUE est cherchée dans le paquet « cuesdk » installé.

from pathlib import Path

block_cipher = None

datas = [
    ('sc_4dx.ico', '.'),
    ('sc_4dx_256.png', '.'),
    ('fonts/SairaCondensed-Regular.ttf', 'fonts'),
    ('fonts/SairaCondensed-SemiBold.ttf', 'fonts'),
    ('fonts/SairaCondensed-Bold.ttf', 'fonts'),
]
try:                                    # iCUE optionnel : sans cuesdk, l'exe est compilé sans RGB
    import cuesdk
    for dll in (Path(cuesdk.__file__).parent / 'bin').glob('*.dll'):
        datas.append((str(dll), 'cuesdk/bin'))
except Exception as exc:
    print(f"[spec] cuesdk absent ({exc}) : exe compilé sans la DLL iCUE")

a = Analysis(
    ['sc_haptic.py'],
    pathex=['.'],
    binaries=[],
    datas=datas,
    hiddenimports=[
        'sounddevice',
        'numpy',
        'pynput',
        'pynput.keyboard',
        'pynput.mouse',
        'pynput.keyboard._win32',
        'pynput.mouse._win32',
        'pystray',
        'pystray._win32',
        'PIL',
        'PIL.Image',
        'PIL.ImageDraw',
        'tkinter',
        'tkinter.ttk',
        'tkinter.messagebox',
        'tkinter.filedialog',
        'cuesdk',
        'xml.etree.ElementTree',
        'grpc',
        'grpc._cython',
        'grpc._cython.cygrpc',
        'google.protobuf',
        'google.protobuf.descriptor_pb2',
        'google.protobuf.descriptor_pool',
        'google.protobuf.message_factory',
        'google.protobuf.json_format',
        'google.protobuf.timestamp_pb2',
        'google.protobuf.duration_pb2',
        'google.protobuf.empty_pb2',
        'google.protobuf.any_pb2',
        'google.protobuf.wrappers_pb2',
        'google.protobuf.struct_pb2',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'matplotlib',
        'scipy',
        'pandas',
        'IPython',
        'jupyter',
        'pygame',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='SC-4DX',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,                 # UPX augmente les faux positifs antivirus
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='sc_4dx.ico',
    uac_admin=False,
    version='version.txt',
)
