"""Offline-runtime write-scope checks (#263), with no application imports."""

import ast
import builtins
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest


HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / "src/pixivvault_nicegui/native_startup.py"
ENV_KEYS = ("TEMP", "TMP", "TMPDIR", "NICEGUI_STORAGE_PATH", "WEBVIEW2_USER_DATA_FOLDER",
            "CUDA_CACHE_PATH", "OPENCV_OPENCL_CACHE_DIR")


def other_manifest(root):
    result = {}
    for entry in root.rglob("*"):
        relative = entry.relative_to(root)
        if relative.parts[0] != "runtime":
            result[relative.as_posix()] = "directory" if entry.is_dir() else sha256(entry.read_bytes()).hexdigest()
    return result


def runtime_scope(root):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in ("_prepare_runtime", "native_runtime")]
    assert len(functions) == 2

    def assert_chain(path):
        path.resolve().relative_to(root)

    def owned_marker(path, marker, identity):
        assert path == root and (path / marker).read_bytes() == identity

    profile_stub = SimpleNamespace(
        PROFILE_MARKER=".test-fixture", PROFILE_IDENTITY=b"local test marker",
        _owned_marker=owned_marker, _assert_chain=assert_chain)

    def imports(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 1 and name == "native_profile":
            return profile_stub
        if level == 0 and name in ("tempfile", "uuid"):
            return builtins.__import__(name, globals, locals, fromlist, level)
        raise AssertionError(f"unexpected import: {name}")

    def unexpected_uri(*args, **kwargs):
        raise AssertionError("offline runtime must not dispatch a URI")

    namespace = {
        "__builtins__": {**vars(builtins), "__import__": imports},
        "_SESSION_MARKER": ".test-runtime-marker", "contextmanager": contextmanager,
        "os": os, "native_temp": None, "prepare_uri_runtime": unexpected_uri,
    }
    exec(compile(ast.Module(body=functions, type_ignores=[]), SOURCE, "exec"), namespace)
    return namespace["native_runtime"]


class OfflineWriteScopeTests(unittest.TestCase):
    def exercise(self, *, fail):
        with tempfile.TemporaryDirectory(prefix="backlog-263-local-", dir=HERE) as temp:
            root = Path(temp).resolve()
            (root / ".test-fixture").write_bytes(b"local test marker")
            (root / "profile.sqlite3").write_bytes(b"inert unreadable placeholder, not a database")
            (root / "settings.json").write_bytes(b'{"theme":"dark"}')
            (root / "cache" / "empty-directory").mkdir(parents=True)
            (root / "cache" / "index.bin").write_bytes(b"local cache sentinel")
            before = other_manifest(root)
            self.assertEqual(len(before), 6)
            before_env = {key: os.environ.get(key) for key in ENV_KEYS}
            before_temp = tempfile.tempdir
            native_runtime = runtime_scope(root)

            def enter_scope():
                with native_runtime(root, uri=False) as webview:
                    for key in ENV_KEYS:
                        Path(os.environ[key]).relative_to(root / "runtime")
                    self.assertEqual(Path(tempfile.tempdir), webview.parent)
                    self.assertEqual(other_manifest(root), before)
                    if fail:
                        raise RuntimeError("controlled scope exit")

            if fail:
                with self.assertRaisesRegex(RuntimeError, "controlled scope exit"):
                    enter_scope()
            else:
                enter_scope()
            self.assertEqual(other_manifest(root), before)
            self.assertEqual({key: os.environ.get(key) for key in ENV_KEYS}, before_env)
            self.assertEqual(tempfile.tempdir, before_temp)

    def test_normal_runtime_exit_only_changes_runtime_tree(self):
        self.exercise(fail=False)

    def test_exceptional_runtime_exit_only_changes_runtime_tree(self):
        self.exercise(fail=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
