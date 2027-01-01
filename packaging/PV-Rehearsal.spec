# -*- mode: python ; coding: utf-8 -*-
# Build from the explicitly supplied product source and locked environment.
import os, hashlib, shutil
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules, copy_metadata

source = Path(os.environ['PV_REHEARSAL_SOURCE']).resolve() / 'src'
recipe = Path(SPECPATH).resolve()
own_ui = source / 'pixivvault_nicegui' / 'ui'
ui_assets = sorted(own_ui.glob('*.js')) + sorted(own_ui.glob('*.css'))
if len([p for p in ui_assets if p.suffix == '.js']) != 13:
    raise SystemExit('fixed source UI data count does not match candidate')

datas = [(str(p), 'pixivvault_nicegui/ui') for p in ui_assets]
datas += [(str(p), 'pixivvault_nicegui/assets') for p in sorted((source / 'pixivvault_nicegui' / 'assets').glob('icon.*'))]
binaries = []
hiddenimports = ['clr', 'uvicorn.logging', 'uvicorn.loops.auto', 'uvicorn.protocols.http.auto',
                 'uvicorn.protocols.websockets.auto', 'uvicorn.lifespan.on',
                 'webview.platforms.winforms', 'webview.platforms.edgechromium']

def keep_runtime_modules(name):
    return not any(part in ('tests', 'test', 'testing', 'benchmarks', 'examples') for part in name.split('.'))

for package in ('nicegui', 'webview', 'pythonnet', 'clr_loader', 'pystray',
                'win11toast', 'winrt', 'imageio', 'av', 'onnxruntime'):
    datas += collect_data_files(package, excludes=['**/tests/**', '**/test/**', '**/examples/**'])
    binaries += collect_dynamic_libs(package)
    hiddenimports += collect_submodules(package, filter=keep_runtime_modules, on_error='warn once')

for dist in ('nicegui','Pillow','cryptography','pywebview','pystray','win11toast','numpy',
             'opencv-python','imageio','av','pythonnet','clr-loader','onnxruntime-gpu'):
    datas += copy_metadata(dist)

# ORT preload_dlls looks for these wheel paths relative to onnxruntime.
site = Path(os.environ['PV_REHEARSAL_SITE']).resolve()
for dll in sorted((site / 'nvidia').rglob('*.dll')):
    binaries.append((str(dll), str(dll.parent.relative_to(site))))
if not any((site / 'nvidia').rglob('cudnn64_9.dll')):
    raise SystemExit('locked NVIDIA runtime DLLs absent')

# Preserve one coherent OpenSSL runtime. PyInstaller dependency discovery may
# otherwise see the same import names in unrelated PATH/package locations.
ssl_dir = Path(os.environ['PV_OPENSSL_EXACT_DIR']).resolve()
ssl_hashes = {
 'libcrypto-3.dll': 'E03DD02FDCFB791981C9962827CFCF495F2A47A514C1526EFB57F847A9DF514A',
 'libssl-3.dll': '1E4BC0638682BFCBB36F4465D6A2E9944D917A60F05ECC8DDF9E96847E05E13F',
}
for name, expected in ssl_hashes.items():
    dep = ssl_dir / name
    if not dep.is_file() or dep.is_symlink():
        raise SystemExit('locked OpenSSL dependency absent')
    with dep.open('rb') as f:
        if hashlib.file_digest(f,'sha256').hexdigest().upper()!=expected:
            raise SystemExit('locked OpenSSL dependency hash changed')
    binaries.append((str(dep), '.'))

analysis = Analysis(
    [str(recipe / 'launch_rehearsal.py')],
    pathex=[str(source)],
    binaries=list(dict.fromkeys(binaries)),
    datas=list(dict.fromkeys(datas)),
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

# Destination-first reportable invariant, independent of loader search order.
analysis.binaries = [
  entry for entry in analysis.binaries
  if Path(entry[0]).name.lower() not in ssl_hashes
  and Path(entry[1]).name.lower() not in ssl_hashes
]
analysis.binaries += [(name, str(ssl_dir / name), 'BINARY') for name in sorted(ssl_hashes)]

pyz = PYZ(analysis.pure)
exe = EXE(pyz, analysis.scripts, [],
          exclude_binaries=True, name='PixivVault',
          debug=False, bootloader_ignore_signals=False, strip=False,
          upx=False, console=False, icon=str(source / 'pixivvault_nicegui' / 'assets' / 'icon.ico'))
dist = COLLECT(exe, analysis.binaries, analysis.datas,
               strip=False, upx=False, name='PixivVault')

# The native default lives beside the executable, outside _internal.
model = Path(os.environ['PV_EGARA_MODEL'])
dest = Path(dist.name) / 'models' / 'egara_bb.onnx'
dest.parent.mkdir()
shutil.copyfile(model, dest)
with dest.open('rb') as stream:
    if hashlib.file_digest(stream, 'sha256').hexdigest() != 'e50f28211feaef50e80b8bece55bbfae15d3319a70fbd568476bc84c8037f5af':
        raise SystemExit('unexpected EgaraNet model digest')
