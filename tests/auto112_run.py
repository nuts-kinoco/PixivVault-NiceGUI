"""Execute only explicit test contracts and print traces, one ≤6s process each."""
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
from time import monotonic
HERE=Path(__file__).resolve().parent
CASES={
 'auto112_local.py':'0003 0004 0005 0188 0189 0190 0191 0192 0193 0194 0195 0196 0202 0206 0207 0757 0758 0759',
 'auto112_zoom_source.py':'1054 1056 1058',
}
if __name__=='__main__':
    for case, ids in CASES.items():
        for number in ids.split():
            uid='UC-'+number
            obs=datetime.now().astimezone().isoformat(); start=monotonic()
            try:
                run=subprocess.run([sys.executable,'-I','-B',str(HERE/case),uid],capture_output=True,text=True,encoding='utf8',errors='replace',timeout=6)
                code,out,err=run.returncode,run.stdout.strip(),run.stderr.strip()
            except subprocess.TimeoutExpired:
                code,out,err=None,'','case timeout (6s)'
            print(json.dumps(dict(id=uid,case=case,observed=obs,duration=round(monotonic()-start,3),exit=code,stdout=out,stderr=err,diagnostic_only=uid=='UC-0194'),ensure_ascii=True),flush=True)
