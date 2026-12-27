# pacs_web.spec
# PyInstaller spec for PACS Admin Tool (Web Server)
# Build with: pyinstaller pacs_web.spec

import sys
import os
from PyInstaller.utils.hooks import collect_all, collect_submodules

# Collect all pynetdicom and pydicom data/submodules
pynetdicom_datas, pynetdicom_binaries, pynetdicom_hiddenimports = collect_all('pynetdicom')
pydicom_datas, pydicom_binaries, pydicom_hiddenimports = collect_all('pydicom')
# GDCM decodes compressed pixel data for the anonymisation relay's blackout;
# pydicom imports it lazily, so PyInstaller cannot find it on its own.
try:
    gdcm_datas, gdcm_binaries, gdcm_hiddenimports = collect_all('gdcm')
except Exception:
    gdcm_datas, gdcm_binaries, gdcm_hiddenimports = [], [], []

all_datas = (
    pynetdicom_datas
    + pydicom_datas
    + gdcm_datas
    + [('locales/*.json',       'locales')]
    + [('hl7_templates/*.hl7',  'hl7_templates')]
    + [('web/static/*',         'web/static')]
    + [('icon.png',             '.')]
    + [('icon.ico',             '.')]
)
all_binaries  = pynetdicom_binaries + pydicom_binaries + gdcm_binaries
all_hidden    = (
    pynetdicom_hiddenimports
    + pydicom_hiddenimports
    + collect_submodules('pynetdicom')
    + collect_submodules('pydicom')
    + ['hl7', 'regex', 'flask', 'flask_socketio',
       'simple_websocket', 'engineio', 'socketio',
       'engineio.async_drivers.threading',
       'engineio.async_threading',
       'socketio.async_drivers.threading',
       'threading', 'socket', 'json', 'logging']
    + collect_submodules('engineio')
    + collect_submodules('socketio')
    + collect_submodules('simple_websocket')
    + collect_submodules('pystray')
    + ['PIL', 'PIL.Image']
    + gdcm_hiddenimports + ['gdcm', 'numpy']
    + collect_submodules('dicom')
    # Windows service support (winservice.py); pywin32 is Windows-only.
    + (['win32timezone', 'win32serviceutil', 'win32service', 'win32event',
        'servicemanager', 'pywintypes'] if sys.platform == 'win32' else [])
)

a = Analysis(
    ['webmain.py'],
    pathex=['.'],
    binaries=all_binaries,
    datas=all_datas,
    hiddenimports=all_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # numpy is needed: pixel previews and the relay's burned-in blackout.
    excludes=['matplotlib', 'scipy', 'cv2',
              'pandas', 'IPython', 'jupyter',
              'tkinter', 'tkinter.ttk', 'tkinter.messagebox',
              'tkinter.filedialog', 'tkinter.scrolledtext'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='PacsAdminToolWeb',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,          # No console window — runs silently (e.g. Task Scheduler)
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='icon.ico',
    version='version_info_web.py',
)
