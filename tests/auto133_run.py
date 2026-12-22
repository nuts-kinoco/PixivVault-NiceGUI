"""Run just the isolated UI component cases, with separate watchdogs; emit JSON."""
import datetime as dt
import json
import pathlib
import subprocess
import sys
import time

ROOT=pathlib.Path(__file__).resolve().parents[1]
groups={'auto133_local_ui.cjs':'1006 1007 1008 1009 1034 1035 1038 1041','auto133_handlers.py':'0880 0895 0116 1028 1063 1064','auto133_layout.py':'0101 0102 0103 0343 0344 1043 1044'}
if __name__=='__main__':
    for file,ids in groups.items():
        for number in ids.split():
            id='UC-'+number
            script=str(ROOT/'tests'/file)
            # -I -B: no user-site, environment import path or pycache; explicitly import only our test helpers.
            cmd=(['node',script,id] if file.endswith('.cjs') else [sys.executable,'-I','-B','-c',
                "import sys,runpy,pathlib;sys.argv=sys.argv[1:];sys.path.insert(0,str(pathlib.Path(sys.argv[0]).parent));runpy.run_path(sys.argv[0],run_name='__main__')",script,id])
            when=dt.datetime.now().astimezone().isoformat();t=time.monotonic()
            try:
                r=subprocess.run(cmd,cwd=ROOT,capture_output=True,text=True,encoding='utf8',errors='replace',timeout=7);code=r.returncode;out=r.stdout.strip();err=r.stderr.strip()
            except subprocess.TimeoutExpired:
                code=None;out='';err='timeout (7s)'
            print(json.dumps(dict(id=id,case=file,observed=when,seconds=round(time.monotonic()-t,3),exit=code,stdout=out,stderr=err),ensure_ascii=True),flush=True)
