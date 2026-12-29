# -*- mode: python ; coding: utf-8 -*-
# MvLyrics Windows 桌面版（PyInstaller 打包配置）
#
#   cd F:\AI\范例\mvlyrics-docker
#   py -3.12 -m PyInstaller mvlyrics-desktop.spec --noconfirm --clean
#
# 产物：dist\MvLyrics.exe（单文件，内置 app.py / index.html / core.pyw / ffmpeg / yt-dlp / SMB 依赖）
from PyInstaller.utils.hooks import collect_all

datas = [
    ('index.html', '.'),
    ('core.pyw', '.'),
    ('assets/mvlyrics.ico', 'assets'),
]
binaries = []
hiddenimports = [
    'requests', 'numpy', 'yt_dlp', 'imageio_ffmpeg',
    'smbclient', 'smbprotocol', 'spnego', 'sspilib', 'cryptography', 'certifi',
]

# ffmpeg 二进制（imageio_ffmpeg）与 yt-dlp 整个包都要带上
for pkg in ('imageio_ffmpeg', 'yt_dlp'):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

a = Analysis(
    ['desktop.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'pandas', 'scipy', 'PIL', 'IPython', 'pytest'],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='MvLyrics',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/mvlyrics.ico',
)
