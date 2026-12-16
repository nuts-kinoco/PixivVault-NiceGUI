import ast
import getpass
import os
import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_tracked_files_do_not_contain_current_user_windows_path():
    username = re.escape(getpass.getuser().encode())
    pattern = re.compile(rb'(?i)\b[a-z]:[\\/]{1,2}users[\\/]{1,2}' + username + rb'(?=[\\/\s"\x27:]|$)')
    paths = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).split(b'\0')
    hits = []
    for raw in paths:
        if raw:
            path = ROOT / os.fsdecode(raw)
            if path.is_file():
                data = path.read_bytes()
                if data.startswith((b'\xff\xfe', b'\xfe\xff')):
                    data = data.decode('utf-16', errors='replace').encode('utf-8')
                if pattern.search(data):
                    hits.append(path.relative_to(ROOT).as_posix())
    assert not hits, hits


def test_original_measurement_scripts_accept_python_environment_override(monkeypatch):
    monkeypatch.setenv('PV_ORIGINAL_PYTHON', 'chosen-python')
    for name in ('verify/d6e-20261121/measure.py', 'verify/d6final-20261122/rank_measure.py',
                 'verify/d6real-20261121/rank_measure.py'):
        tree = ast.parse((ROOT / name).read_text(encoding='utf-8-sig'))
        assignment = next(n for n in tree.body if isinstance(n, ast.Assign)
                          and any(isinstance(t, ast.Name) and t.id in ('ORIGINAL_PYTHON', 'PYTHON')
                                  for t in n.targets))
        namespace = {'Path': Path, 'os': os, 'sys': sys}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[assignment], type_ignores=[])), name, 'exec'), namespace)
        actual = namespace.get('ORIGINAL_PYTHON') or namespace['PYTHON']['original']
        assert actual == Path('chosen-python')


def test_original_web_launcher_parses_and_accepts_python_override():
    launcher = ROOT / 'tools/original_run/run_original_web.ps1'
    assert 'PV_ORIGINAL_PYTHON' in launcher.read_text(encoding='utf-8-sig')
    path = str(launcher).replace("'", "''")
    script = f"$e=$null; $t=$null; [void][System.Management.Automation.Language.Parser]::ParseFile('{path}',[ref]$t,[ref]$e); if ($e.Count) {{ exit 1 }}"
    result = subprocess.run(['powershell', '-NoProfile', '-Command', script], capture_output=True)
    assert result.returncode == 0
