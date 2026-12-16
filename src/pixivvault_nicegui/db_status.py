"""DB状態バナー（元 gui.py:470-483 / main.py:357-364）。

「本番DB」は管理保存先を使用する起動モードの名称で、実DBの識別ではない。
正規の隔離試験起動では管理保存先を使っても本番とは表示しない。
"""
import os

from . import test_owner_runtime


def db_status(services):
    """(本番相当の通常運用か, 表示文) を返す。"""
    isolated = test_owner_runtime.owner_root() is not None
    root = getattr(services, 'pixiv_download_root', None)
    if root is not None:
        label = "隔離試験" if isolated else "本番DBを使用中"
        return not isolated, f"{label}: {os.path.abspath(root)}"
    prefix = "隔離試験 · DB" if isolated else "DB"
    for name in ('library_readonly_db', 'download_sandbox', 'learning_sandbox'):
        path = getattr(services, name, None)
        if path is not None:
            return False, f"{prefix}: {os.path.abspath(path)}"
    return False, f"{prefix}: なし（サンプル作品・保存しません）"
