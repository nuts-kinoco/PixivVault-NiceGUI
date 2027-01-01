"""Check that the exported history can reopen without transplanting in-flight ZIPs."""
import json
from pathlib import Path
import re

from .fs_paths import native_io_path
from .legacy_zip_export import verified_zip_digest
from .managed_downloads import _read_bounded, _json_unique
from .save_exports import SaveExports, _read_zip_mutation_note, digest

def require(value):
    if not value: raise ValueError('export record unit is incomplete')

def packet(path):
    return json.loads(_read_bounded(path,2_000_000),object_pairs_hook=_json_unique)

def archive_name(name):
    return (isinstance(name,str) and Path(name).name==name and ':' not in name
            and name.endswith('.zip') and '/' not in name and '\\' not in name)

def verify_exports(staged, source, rows):
    # Finished rows and replay evidence come from the staged SQLite snapshot.
    for row in rows:
        if row.kind not in {'bookmark-projection','author-projection','auto-zip'}: continue
        require(re.fullmatch(r'[a-f0-9]{64}',row.target_id))
        identity=packet(staged/(row.target_id+'.json'))
        require(digest(identity)==row.target_id)
        if row.state=='done':
            require(row.result==row.target_id+'.export.json')
            require(packet(staged/row.result).get('source')==identity)

    # Do not recover, rename, remove or open a writer on the source. A
    # committed ZIP may be separately kept; a scratch stage may not be used
    # as recovery evidence in the portable copy. An already-complete pending
    # publication is legitimate and does not block an ordinary backup.
    recoverable={}
    archives=native_io_path(source)/'archives'
    for m in staged.glob('zip-mutation-*.json'):
        try: v=_read_zip_mutation_note(m)
        except (ValueError,UnicodeDecodeError,TypeError): continue  # owner discards an incomplete journal on open
        name=v.get('archive'); old=v.get('previous_archive')
        require(archive_name(name) and (old is None or archive_name(old)))
        before=v.get('before'); after=v.get('after')
        require(re.fullmatch(r'[a-f0-9]{64}',before or '') and re.fullmatch(r'[a-f0-9]{64}',after or ''))
        target=archives/name
        if old is not None:
            require(old!=name and before==after and ((archives/old).is_file() != target.is_file()))
            if not target.is_file(): target=archives/old
        require(target.is_file())
        actual=verified_zip_digest(target)
        require(actual in (before,after))
        if actual==after:
            for member in v.get('receipts',()):
                require(re.fullmatch(r'[a-f0-9]{64}\.export\.json',member or ''))
                receipt=packet(staged/member)
                require(digest(receipt['source'])+'.export.json'==member and
                        (receipt['sha256'] in (before,after) if old is None else receipt['archive'] in (name,old)))
            if 'publication' in v:
                k=v['publication'];require(re.fullmatch(r'[a-f0-9]{64}',k))
                recoverable[k]=(name,after,before)
    for p in staged.glob('*.zip-pending.json'):
        k=p.name.removesuffix('.zip-pending.json')
        identity=packet(staged/(k+'.json'))
        require(digest(identity)==k)
        note=SaveExports._read_zip_pending(p,identity)
        completed=staged/(k+'.export.json')
        if completed.is_file():
            v=packet(completed)
            require(v.get('source')==identity and v.get('archive')==note['archive'] and v.get('sha256')==note['sha256'])
        else:
            require(recoverable.get(k)==(note['archive'],note['sha256'],note.get('previous_sha256')))
    for k in recoverable:
        require((staged/(k+'.zip-pending.json')).is_file())
