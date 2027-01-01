"""Compile only the zoom script string factory, not the viewer module."""
import subprocess
import sys
from types import SimpleNamespace as N
from pathlib import Path
import ast

if __name__=='__main__':
    root=Path(__file__).resolve().parents[1]
    source=root/'src/pixivvault_nicegui/ui/artwork_viewer.py'
    node,=[n for n in ast.walk(ast.parse(source.read_text(encoding='utf-8'))) if isinstance(n,ast.FunctionDef) and n.name=='_zoom_script']
    env={}
    exec(compile(ast.Module(body=[node],type_ignores=[]),'isolated source string','exec'),env)
    code=env['_zoom_script'](N(root=N(html_id='blank-zoom')))
    run=subprocess.run(['node',str(Path(__file__).with_name('auto112_zoom.cjs')),sys.argv[1]],input=code,encoding='utf8',text=True,capture_output=True,timeout=3)
    if run.returncode:
        print(run.stderr);sys.exit(run.returncode)
    print(run.stdout.strip())
