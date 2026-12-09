"""Check native runtime imports with the Python intended for deployment."""
from importlib import import_module
from pixivvault_nicegui.notifications import _prepare_winrt_import


def check(load=import_module):
    failed = False
    for name in ('pystray', 'PIL.Image', 'PIL.ImageDraw', 'webview', 'win11toast', 'pixivvault_nicegui.bootstrap'):
        try:
            if name == 'win11toast':
                _prepare_winrt_import()
            module = load(name)
            if name == 'win11toast' and not callable(getattr(module, 'toast', None)):
                raise ImportError('notification entry unavailable')
        except Exception as exc:
            print(f'{name}: {type(exc).__name__}')
            failed = True
        else:
            print(f'{name}: OK')
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(check())
