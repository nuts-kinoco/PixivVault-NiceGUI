"""No-import regression for first-profile creation error presentation (#263)."""

import ast
import builtins
from pathlib import Path
from types import SimpleNamespace
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "src/pixivvault_nicegui/bootstrap.py"


class ProfileError(ValueError):
    pass


def profile_open_path(store, notices, unavailable):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    run = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_run")
    branch = next(node for node in run.body if isinstance(node, ast.If)
                  and ast.unparse(node.test) == "config.profile_root is not None")
    start = next(i for i, node in enumerate(branch.body) if isinstance(node, ast.Assign)
                 and ast.unparse(node.targets[0]) == "new_profile")
    # Extract only the pre-open classification and the actual open/error branch.
    # No other application imports or startup code execute.
    run.body = branch.body[start:start + 2] + ast.parse("return store").body
    errors = SimpleNamespace(NativeProfileLocationError=ValueError, show_profile_location_error=notices.append)
    diagnostics = SimpleNamespace(warn_unavailable=lambda: notices.append("diagnostic only"))

    def relative_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 1 and name == "native_startup":
            return errors
        if level == 1 and name == "crash_evidence":
            return diagnostics
        raise AssertionError(f"unexpected import: {name}")

    namespace = {
        "__builtins__": {**vars(builtins), "__import__": relative_import},
        "NativeProfileStore": store,
        "NativeProfileError": ProfileError,
        "_run_unavailable_profile": unavailable,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[run], type_ignores=[])), SOURCE, "exec"), namespace)
    return namespace["_run"]


class CreateErrorTests(unittest.TestCase):
    def check_result(self, *, existed, failure):
        notices, offline = [], []
        root = SimpleNamespace(exists=lambda: existed)
        result_store = object()

        def store(target):
            self.assertIs(target, root)
            if failure is not None:
                raise failure
            return result_store

        runner = profile_open_path(store, notices, lambda *args: offline.append(args) or "offline")
        result = runner(SimpleNamespace(profile_root=root), None, None, None)
        return result, notices, offline, result_store

    def assert_first_failure(self, failure):
        result, notices, offline, _ = self.check_result(existed=False, failure=failure)
        self.assertEqual((result, offline), (2, []))
        self.assertEqual(len(notices), 1)
        self.assertIn("起動設定を作成できません", str(notices[0]))

    def test_first_creation_os_error_shows_creation_failure(self):
        self.assert_first_failure(PermissionError())

    def test_first_creation_profile_error_shows_creation_failure(self):
        self.assert_first_failure(ProfileError())

    def test_existing_error_uses_original_offline_branch(self):
        result, notices, offline, _ = self.check_result(existed=True, failure=ProfileError())
        self.assertEqual((result, notices, len(offline)), ("offline", [], 1))

    def test_successful_first_creation_is_unchanged(self):
        result, notices, offline, store = self.check_result(existed=False, failure=None)
        self.assertIs(result, store)
        self.assertEqual((notices, offline), ([], []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
