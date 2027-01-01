"""Read-only consistency checks for multi-file snapshots, before publication."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from .fs_paths import native_io_path, sqlite_readonly_uri

def require(value):
    if not value:
        raise ValueError('incomplete portable record unit')

def job_sets(root):
    from .job_service import read_job_records, verify_job_schema, JobStorageError
    try:
        with closing(sqlite3.connect(sqlite_readonly_uri(root/'jobs.sqlite3'), uri=True)) as db:
            verify_job_schema(db)
            return read_job_records(db)
    except JobStorageError as exc:
        raise ValueError('invalid retained jobs') from exc

def jobs(root):
    live, ops, retained = job_sets(root)
    return tuple((retained | live).values()), tuple((op,jid) for op,(jid,_) in ops.items())

def verify(stage, records, targets):
    from .managed_novel_jobs import ManagedNovelJobs, NovelJobIntent, KIND, _MARKER as NJ_MARK
    from .novel_storage import ROOT_MARKER, _MARKER as NE_MARK, _json_bytes
    from .managed_ugoira import MARKER as U_MARK, _IDENTITY as U_ID, _gif_completion, _mp4_completion
    from .ugoira_storage import MARKER as UF_MARK, _completion_bytes
    from .extension_application import OWNER_MARKER, OWNER_CONTENT

    def contents(root, name, expected):
        require((root/name).read_bytes() == expected)

    from .learning_service import LearningService
    for where, marker in [('discovery','.pixivvault-managed-discovery.json'),('sandbox','.pixivvault-synthetic-learning.json')]:
        learning = stage/'data/learning'/where
        if (learning/marker).exists() or (learning/'learning.sqlite3').exists():
            value = json.loads((learning/marker).read_bytes())
            require(isinstance(value,dict) and re.fullmatch(r'[a-f0-9]{32}',value.get('instance_id','')))
            LearningService._validate_database_identity(learning/'learning.sqlite3',value)

    side = stage/'data/learning/discovery/d2-new-unread'
    if side.is_dir():
        from .discovery_sidecars import UNREAD
        UNREAD.validate(side)

    root = stage/'data/jobs/managed'
    if (root/'jobs.sqlite3').is_file():
        from .managed_download_requests import ManagedDownloadRequests
        live, ops, _ = job_sets(root)
        by_job = {}
        for op,(jid,_) in ops.items():
            by_job.setdefault(jid,[]).append(op)
        ManagedDownloadRequests.portable_reader(root/'requests',stage/'data/storage/managed').accepted_records(
            live.values(), lambda jid:by_job.get(jid,()))

    root = stage/'data/jobs/novels'
    if root.exists():
        contents(root,'.pixivvault-novel-jobs.json',NJ_MARK)
        contents(root,Path('exports')/ROOT_MARKER,NE_MARK)
        rows, ops = jobs(root)
        j = root/'novel-journal.json'
        if not j.is_file():
            require(not rows)
        else:
            journal = ManagedNovelJobs._decode_journal(j.read_bytes())
            by_job = {}
            for op, jid in ops:
                by_job.setdefault(jid, []).append(op)
            for row in rows:
                intent = ManagedNovelJobs.accepted_intent(journal,row,by_job.get(row.job_id,()))
                stored = journal['jobs'].get(row.job_id)
                if stored:
                    require(stored['fingerprint'] == ManagedNovelJobs._fingerprint(row,intent))
                    require(ManagedNovelJobs.publication_within_attempt(row,stored['pending']))
                if row.state != 'done': continue
                require(intent.target in journal['active'])
                proof = journal['jobs'][row.job_id]['pending']
                require(proof and row.result == proof['relative_receipt'])
                rel = 'data/jobs/novels/exports/' + row.result
                require(records.get(rel) == proof['sha256'])
                folder = (stage/rel).parent
                contents(folder,'completion.json',_json_bytes(dict(schema=1,generation=folder.name,
                                                                   receipt_sha256=proof['sha256'])))
            # A visible work may outlive its job/operation. Resolve its active
            # binding through the same read-only path as the current-work owner.
            candidates = {}
            for spec in journal['intents'].values():
                candidates.setdefault(NovelJobIntent(**spec).target,[]).append(spec)
            for target, active in journal['active'].items():
                ManagedNovelJobs.active_intent(journal,target,active,specs=candidates.get(target,()))
                proof = active['proof']
                relative = 'data/jobs/novels/exports/' + proof['relative_receipt']
                require(records.get(relative) == proof['sha256'])
                folder = (stage/relative).parent
                contents(folder,'completion.json',_json_bytes(dict(schema=1,generation=folder.name,
                                                                   receipt_sha256=proof['sha256'])))
    # A view/batch ledger without its fixed owner witness cannot even be
    # opened. Check only the marker contracts already enforced by the owners.
    viewer = stage/'data/storage/managed/viewer-pages'
    if viewer.exists():
        from .managed_viewer_page import PAGE_IDENTITY,PAGE_MARKER
        require(json.loads((viewer/PAGE_MARKER).read_bytes()) == PAGE_IDENTITY)
    batch = stage/'data/jobs/batch-runs'
    if batch.exists():
        from .batch_runs import MARKER,IDENTITY,DATABASE
        contents(batch,MARKER,IDENTITY)
        require((batch/DATABASE).is_file())

    root = stage/'data/jobs/ugoira'
    if root.exists():
        contents(root,U_MARK,U_ID)
        from .ugoira_storage import _MARKER_BYTES
        if (root/'media').exists():
            contents(root/'media',UF_MARK,_MARKER_BYTES)
            contents(root/'media','.writer.lock',b'0')
        rows, _ = jobs(root)
        # A queued practical job may not have fetched its source yet. Once a
        # pointer is present its immutable proof must travel with it, irrespective
        # of the current job state or whether that particular job is retained.
        for ptr in (root/'requests').glob('*/source-pointer.json'):
            require(re.fullmatch(r'[0-9a-f]{64}',ptr.parent.name))
            note=json.loads(ptr.read_bytes())
            require(isinstance(note,dict) and set(note)=={'folder','sha256'} and
                    re.fullmatch(r'[0-9a-f]{32}',note.get('folder','')) and
                    re.fullmatch(r'[0-9a-f]{64}',note.get('sha256','')))
            require(json.loads((root/'request-incomplete'/note['folder']/'source-proof.json').read_bytes())==note)
        for row in rows:
            if row.state not in ('done','queued','running','paused'):continue
            key=row.target_id;require(re.fullmatch(r'[a-f0-9]{64}',key))
            packet=(root/'requests'/key/'intent.json').read_bytes()
            require(hashlib.sha256(packet).hexdigest()==key)
        for row in rows:
            if row.state != 'done': continue
            key = row.target_id
            require(re.fullmatch(r'[a-f0-9]{64}',key))
            request = root/'requests'/key
            intent = (request/'intent.json').read_bytes()
            require(hashlib.sha256(intent).hexdigest() == key)
            if json.loads(intent).get('version') == 2:
                pointer = json.loads((request/'source-pointer.json').read_bytes())
                require(set(pointer)=={'folder','sha256'} and re.fullmatch(r'[a-f0-9]{32}',pointer['folder']))
                require(json.loads((root/'request-incomplete'/pointer['folder']/'source-proof.json').read_bytes()) == pointer)
            require(isinstance(row.result,str) and re.fullmatch(r'(?:media/frames|gifs|mp4s)/[0-9a-f]{32}/receipt\.json',row.result))
            rel = 'data/jobs/ugoira/' + row.result
            require(rel in records)
            folder = (stage/rel).parent
            receipt = (stage/rel).read_bytes()
            expected = (_gif_completion(folder.name,receipt) if row.result.startswith('gifs/')
                        else _mp4_completion(folder.name,receipt) if row.result.startswith('mp4s/')
                        else _completion_bytes(folder.name,records[rel]))
            contents(folder,'completion.json',expected)
            packet = json.loads(receipt)
            if not row.result.startswith('media/frames/'):
                frame = packet['source_receipt']
                require(re.fullmatch(r'frames/[a-f0-9]{32}/receipt\.json',frame))
                member = 'data/jobs/ugoira/media/' + frame
                require(records.get(member) == packet['source_sha256'])
                fd = (stage/member).parent
                contents(fd,'completion.json',_completion_bytes(fd.name,records[member]))
                if packet.get('kind') == 'ugoira-gif-reference':
                    ref = packet['gif_receipt']
                    require(re.fullmatch(r'gifs/[a-f0-9]{32}/receipt\.json',ref))
                    member = 'data/jobs/ugoira/' + ref
                    require(records.get(member)==packet['gif_receipt_sha256'])
                    rf = (stage/member).parent
                    contents(rf,'completion.json',_gif_completion(rf.name,(stage/member).read_bytes()))
            else:
                fd = folder
            data = json.loads((fd/'receipt.json').read_bytes())
            expected_frames = [dict(file=f['file'],delay=f['delay']) for f in data['frames']]
            require(json.loads((fd/'ugoira_meta.json').read_bytes()) == {'frames':expected_frames})
    exports=stage/'data/jobs/exports'
    if exports.exists():
        from .legacy_zip_export import EXPORT_IDENTITY, EXPORT_MARKER
        from .backup_export_verify import verify_exports
        src=next((t.source.parent for t in targets if t.relpath in
                 ('data/jobs/exports/'+EXPORT_MARKER,'data/jobs/exports/jobs.sqlite3')),None)
        require(src is not None)
        for folder in (exports,exports/'archives',exports/'projection'):
            if folder==exports or (native_io_path(src)/folder.name).exists():
                require(json.loads((folder/EXPORT_MARKER).read_bytes())==EXPORT_IDENTITY)
        if (exports/'jobs.sqlite3').is_file():
            rows,_=jobs(exports)
        else:
            # A fresh owned export folder can predate the creation of SaveExports.
            # Its owner will initialize the empty queue on first use.
            require(not any(p for p in exports.glob('*.json') if p.name!=EXPORT_MARKER))
            rows=()
        verify_exports(exports,src,rows)
    root = stage/'data/jobs/extension-commands'
    if root.exists():
        contents(root,OWNER_MARKER,OWNER_CONTENT)
        rows, _ = jobs(root)
        require(all(r.kind == 'extension-command' for r in rows))
        with closing(sqlite3.connect(sqlite_readonly_uri(root/'bindings.sqlite3'), uri=True)) as db:
            require(db.execute('PRAGMA application_id').fetchone()[0] == 1347831107)
            db.execute('SELECT parent,key,job FROM children LIMIT 0')
