"""Child processes must use this checkout even when started elsewhere."""

from pathlib import Path
import subprocess
import sys


def test_child_imports_candidate_and_test_helpers(tmp_path):
    root = Path(__file__).resolve().parent.parent
    script = (
        'import pixivvault_nicegui, w_round8_crossing_helper; '
        'print(pixivvault_nicegui.__file__); '
        'print(w_round8_crossing_helper.__file__)'
    )
    result = subprocess.run(
        [sys.executable, '-B', '-c', script], cwd=tmp_path,
        capture_output=True, text=True, check=True, timeout=20,
    )
    package, helper = (Path(line).resolve() for line in result.stdout.splitlines())
    assert package == root / 'src' / 'pixivvault_nicegui' / '__init__.py'
    assert helper == root / 'tests' / 'w_round8_crossing_helper.py'
