"""Practical ugoira selection -> durable queue -> PR35 exports -> verified library."""
from .portable_record_cut import record_commit, record_scope
from .fs_paths import native_io_path
from copy import deepcopy
from dataclasses import dataclass, field
import base64
import hashlib
import json
import os
import stat
from pathlib import Path
import re
from threading import local
from uuid import uuid4
from .managed_ugoira import (
    ManagedUgoiraJobs, ManagedUgoiraError, _candidate, _gif_completion, _json,
    _mp4_completion, _require_job_owner_marker, MAX_INTENT_BYTES,
)
from .managed_downloads import _read_bounded, _safe_path, _write, _fsync_dir, _json_unique
from .media_parity_policy import parse_ugoira_manifest
from .ugoira_archive import inspect_ugoira_archive, MAX_ARCHIVE_BYTES
from . import ugoira_storage as storage
from .job_service import UNFINISHED

FORMATS={'gif':'GIF','mp4':'MP4','frames':'フォルダー'}

def identifier(value):
    if type(value) is not str or re.fullmatch(r'[1-9][0-9]{0,19}',value) is None: raise ManagedUgoiraError()
    return value

def digest(data): return hashlib.sha256(data).hexdigest()

class PinnedUgoiraSource:
    def __init__(self, reader): self.reader=reader
    def describe(self,wid,aid):
        identifier(wid)
        if aid != '':
            identifier(aid)
        self.reader.require_identity()
        if aid == '':
            body = self.reader.get_artwork_metadata_by_id(wid)
            aid = identifier(str(body.get('userId')))
        else:
            body = self.reader.get_artwork_metadata_raw(wid,aid)
        if (str(body.get('id'))!=wid or str(body.get('userId'))!=aid or type(body.get('illustType')) is not int or body['illustType']!=2):
            raise ManagedUgoiraError()
        title=body.get('title'); author=body.get('userName')
        if any(type(t) is not str or not 0<len(t)<=256 or any(ord(c)<32 for c in t) for t in (title,author)):
            raise ManagedUgoiraError()
        manifest=self.reader.get_ugoira_manifest(wid)
        packet=dict(work_id=wid,author_id=aid,title=title,author=author,
                    frames=[dict(file=f.filename,delay=f.delay_ms) for f in manifest.frames])
        revision = body.get("updateDate")
        if type(revision) is str and revision:
            packet["update_date"] = revision
        return packet,manifest
    def current_listing_revision(self,wid,aid):
        revision = self.reader.get_artwork_update_revision(wid,aid,ugoira=True)
        if revision['author_id'] != aid or revision['illustration_type'] != 2:
            raise ManagedUgoiraError()
        return revision['update_date']

    def archive(self,manifest): return self.reader.get_ugoira_archive(manifest)
    def close(self): self.reader.close()

@dataclass(frozen=True)
class UgoiraSelection:
    spec: dict = field(repr=False)
    saved: dict | None = field(repr=False,default=None)

class PracticalUgoiraJobs(ManagedUgoiraJobs):
    retained_lookup = None
    def __init__(self,root,source,*,codec_python=None,startup_checks=None,author_storage=None):
        self.author_storage = author_storage
        self.source=source
        self._fetch_state=local()
        super().__init__(root,codec_python=codec_python,startup_checks=startup_checks)
    def _spec(self,key):
        if re.fullmatch(r'[a-f0-9]{64}',key or '') is None: raise ManagedUgoiraError()
        folder=self.requests/key
        raw=_read_bounded(folder/'intent.json',MAX_INTENT_BYTES)
        if digest(raw)!=key: raise ManagedUgoiraError()
        obj=json.loads(raw,object_pairs_hook=_json_unique)
        if type(obj) is not dict or obj.get('version')!=2: raise ManagedUgoiraError()
        fields={'version','work_id','author_id','title','author','frames','output','predecessor'}
        if set(obj) not in (fields, fields | {'update_date'}): raise ManagedUgoiraError()
        if 'update_date' in obj and (type(obj['update_date']) is not str or not obj['update_date']): raise ManagedUgoiraError()
        identifier(obj['work_id']); identifier(obj['author_id'])
        if obj['output'] not in FORMATS: raise ManagedUgoiraError()
        parse_ugoira_manifest(dict(originalSrc=f"https://i.pximg.net/img-zip-ugoira/offline/{obj['work_id']}_ugoira.zip",frames=obj['frames']),work_id=obj['work_id'])
        return obj
    def preview(self,wid,aid,output,*,listing_revision=None):
        if output not in FORMATS: raise ManagedUgoiraError()
        packet,_=self.source.describe(wid,aid)
        if listing_revision and not packet.get('update_date'):
            packet = dict(packet, update_date=listing_revision)
        saved=self.current(wid,output)
        spec=dict(version=2,**packet,output=output,predecessor=None if saved is None else saved['proof'])
        if saved is None and self.retained_lookup is not None:
            saved = self.retained_lookup(wid, aid, output, update_date=spec.get('update_date'))
        return UgoiraSelection(spec,saved)
    @record_commit(lambda self: self.root)
    def enqueue_selection(self,selection,operation_id,*,reuse_saved=False,return_created=False):
        if type(selection) is not UgoiraSelection: raise ManagedUgoiraError()
        if type(operation_id) is not str or not 1<=len(operation_id)<=128 or any(ord(c)<32 for c in operation_id): raise ManagedUgoiraError()
        spec=deepcopy(selection.spec)
        raw=_json(spec); key=digest(raw)
        if len(raw)>MAX_INTENT_BYTES: raise ManagedUgoiraError()
        with self._accept:
            if self._closing: raise ManagedUgoiraError()
            for job in self.jobs.snapshot():
                if operation_id in self.jobs.operation_ids(job.job_id):
                    if job.target_id!=key: raise ManagedUgoiraError()
                    return (job, False) if return_created else job
            current=self.current(spec['work_id'],spec['output'])
            if reuse_saved and current is not None:
                previous = current['spec']
                if previous['author_id'] != spec['author_id']:
                    raise ManagedUgoiraError()
                if all(previous.get(key) == spec.get(key)
                       for key in (previous.keys() | spec.keys()) - {'predecessor'}):
                    job=self.jobs.retained_job(current['job_id'])
                    return (job, False) if return_created and job is not None else job
            if (None if current is None else current['proof'])!=spec['predecessor']: raise ManagedUgoiraError()
            for job in self.jobs.snapshot():
                other=self._spec(job.target_id)
                if job.state in UNFINISHED and (other['work_id'],other['output'])==(spec['work_id'],spec['output']):
                    if job.target_id!=key: raise ManagedUgoiraError()
            target=self.requests/key
            if not target.exists():
                with self._artifact:
                    self._budget(1,len(raw))
                    stage=self.request_incomplete/uuid4().hex
                    stage.mkdir()
                    _write(stage/'intent.json',raw)
                    _fsync_dir(stage)
                    storage._publish_directory(stage,target)
                    _fsync_dir(self.requests)
            self._spec(key)
            submit=self.jobs.enqueue_with_status if return_created else self.jobs.enqueue
            return submit('ugoira-'+spec['output'],key,
                title=f"うごイラ · {FORMATS[spec['output']]} · ID {spec['work_id']}",operation_id=operation_id)
    def _load(self,key,checkpoint=lambda:None):
        spec=self._spec(key)
        pointer=native_io_path(self.requests/key/'source-pointer.json')
        if not pointer.exists():
            if not getattr(self._fetch_state,'allowed',False): raise ManagedUgoiraError()
            checkpoint()
            packet,manifest=self.source.describe(spec['work_id'],spec['author_id'])
            keys=('work_id','author_id','title','author','frames')
            if {k:packet[k] for k in keys}!={k:spec[k] for k in keys}: raise ManagedUgoiraError()
            def verified_revision(value):
                direct = value.get('update_date')
                if direct:
                    return direct
                lookup = getattr(self.source, 'current_listing_revision', None)
                if lookup is None: raise ManagedUgoiraError()
                return lookup(spec['work_id'],spec['author_id'])
            if 'update_date' in spec and verified_revision(packet)!=spec['update_date']: raise ManagedUgoiraError()
            checkpoint()
            raw=self.source.archive(manifest)
            if "update_date" in spec:
                after,_=self.source.describe(spec["work_id"],spec["author_id"])
                if after!=packet or verified_revision(after)!=spec['update_date']: raise ManagedUgoiraError()
            checkpoint()
            inspection=inspect_ugoira_archive(raw,manifest)
            with self._artifact:
                self._budget(3,len(raw)+2048)
                stage=self.request_incomplete/uuid4().hex
                stage.mkdir()
                _write(stage/'source.zip',raw)
                proof=dict(folder=stage.name,sha256=digest(raw))
                _write(stage/'source-proof.json',_json(proof))
                _fsync_dir(stage)
                temporary=stage/'pointer.json'
                # A prior uncommitted pointer is retained and fails closed.
                _write(temporary,_json(proof))
                _fsync_dir(self.request_incomplete)
                os_replace(temporary,pointer)
                _fsync_dir(pointer.parent)
        return self._read_stored_source(spec, pointer, checkpoint)

    def _read_stored_source(self, spec, pointer, checkpoint=lambda: None):
        """Read the sealed local source; never fetch, create or recover it."""
        proof=json.loads(_read_bounded(pointer,1024),object_pairs_hook=_json_unique)
        if set(proof)!={'folder','sha256'} or re.fullmatch(r'[a-f0-9]{32}',proof['folder']) is None: raise ManagedUgoiraError()
        folder=self.request_incomplete/proof['folder']
        if _read_bounded(folder/'source-proof.json',1024)!=_json(proof): raise ManagedUgoiraError()
        raw=_read_bounded(folder/'source.zip',MAX_ARCHIVE_BYTES)
        if digest(raw)!=proof['sha256']: raise ManagedUgoiraError()
        manifest=parse_ugoira_manifest(dict(originalSrc=f"https://i.pximg.net/img-zip-ugoira/offline/{spec['work_id']}_ugoira.zip",frames=spec['frames']),work_id=spec['work_id'])
        checkpoint()
        return raw,manifest,spec['output'],inspect_ugoira_archive(raw,manifest)
    def run(self,job,context):
        self._fetch_state.allowed=True
        try:
            spec=self._spec(job.target_id)
            current=self.current(spec['work_id'],spec['output'])
            if (None if current is None else current['proof'])!=spec['predecessor']: raise ManagedUgoiraError()
            # Publish the verified mark only after this owner's own checks below.
            result=self._run_generation(job,context)
            context.checkpoint()
            current=self.current(spec['work_id'],spec['output'])
            if (None if current is None else current['proof'])!=spec['predecessor']: raise ManagedUgoiraError()
            storage_owner = getattr(self, 'author_storage', None)
            if storage_owner is not None:
                from dataclasses import replace
                entry = self.entry(replace(job, state='done', result=result), _producing=True)
                storage_owner.publish_media(job, 'ugoira', entry, context.cancel_checkpoint)
            from .saved_media_guard import published_verified
            published_verified(self, 'ugoira', job.job_id, result)
            return result
        finally:
            self._fetch_state.allowed=False
    def entry(self,job, *, _producing=False, checkpoint=lambda: None):
        if job.state!='done': return None
        from .saved_media_guard import require_ugoira_generation
        require_ugoira_generation(self, job.job_id, job.result, producing=_producing)
        spec=self._spec(job.target_id)
        allowed=getattr(self._fetch_state,'allowed',False)
        self._fetch_state.allowed=False
        try: loaded=self._load(job.target_id, checkpoint)
        finally: self._fetch_state.allowed=allowed
        receipt=self._verified_result(job,loaded,checkpoint)
        if receipt is None or receipt!=job.result: raise ManagedUgoiraError()
        proof=dict(job_id=job.job_id,receipt=receipt,sha256=digest(_read_bounded(self.root/receipt,storage.MAX_RECEIPT_BYTES)))
        actual_output = 'gif' if receipt.startswith('gifs/') else spec['output']
        result = dict(spec=spec,proof=proof,job_id=job.job_id,actual_output=actual_output)
        if actual_output == 'gif':
            packet = json.loads(_read_bounded(self.root / receipt, MAX_INTENT_BYTES), object_pairs_hook=_json_unique)
            if packet.get('version') == 4:
                result['gif_receipt'] = packet['gif_receipt']
        from .saved_media_guard import verification_state, UNTRACKED
        status = require_ugoira_generation(self, job.job_id, job.result, producing=_producing)
        verification = verification_state(self)
        if status == UNTRACKED and verification is not None:
            verification.admit_checked('ugoira', job.job_id, job.result)
        return result
    def _completed_jobs(self):
        # Durable accepted operation order identifies jobs after the display
        # window has retired them; the receipt is still verified by entry().
        ordered=[];seen=set()
        for _,jid,kind,_,_ in self.jobs.accepted_operations():
            if jid not in seen and kind in ('ugoira-gif','ugoira-mp4','ugoira-frames'):
                seen.add(jid);ordered.append(jid)
        for jid in reversed(ordered):
            job=self.jobs.retained_job(jid)
            if job is not None and job.state=='done':
                from .saved_media_guard import media_status, PENDING, CORRUPT
                if media_status(self, 'ugoira', job.job_id, generation=job.result) not in (PENDING, CORRUPT):
                    yield job
    def current(self,wid,output):
        for job in self._completed_jobs():
            if job.state!='done': continue
            spec=self._spec(job.target_id)
            if (spec['work_id'],spec['output'])==(wid,output): return self.entry(job)
        return None
    def _damaged_gif_completion(self, job):
        match = re.fullmatch(r'gifs/([a-f0-9]{32})/receipt\.json', job.result or '')
        if match is None or match.group(1) != _candidate(job):
            return False
        folder = self.root / 'gifs' / match.group(1)
        try:
            receipt = _read_bounded(folder / 'receipt.json', MAX_INTENT_BYTES)
            completion = _read_bounded(folder / storage.COMPLETION, 1024)
        except FileNotFoundError:
            return True
        return completion != _gif_completion(match.group(1), receipt)
    def library(self, *, checkpoint=lambda: None, on_damaged=None):
        entries={}
        for job in self._completed_jobs():
            checkpoint()
            if job.state!='done': continue
            try:
                spec=self._spec(job.target_id)
                key=(spec['work_id'],spec['output'])
                if key not in entries:
                    entries[key]=self.entry(job, checkpoint=checkpoint)
            except FileNotFoundError:
                if on_damaged is None:
                    raise
                _require_job_owner_marker(self.root)
                on_damaged()
            except ManagedUgoiraError:
                if not self._damaged_gif_completion(job):
                    raise
                if on_damaged is not None:
                    on_damaged()
        distinct = {}
        for key, entry in entries.items():
            identity = (key[0], entry.get('gif_receipt', entry['proof']['receipt']))
            distinct.setdefault(identity, (key, entry))
        return tuple(entry for key, entry in sorted(distinct.values(), key=lambda pair: pair[0]))
    def saved_work_keys(self, *, metadata_only=False):
        """Count completion metadata; startup summaries must never verify payloads."""
        keys, seen = set(), set()
        for job in self._completed_jobs():
            try:
                spec = self._spec(job.target_id)
                key = spec['work_id'], spec['output']
                if key in seen:
                    continue
                from .saved_media_guard import CORRUPT, PENDING, UNTRACKED, media_status
                status = media_status(self, 'ugoira', job.job_id, generation=job.result)
                if metadata_only and status in (CORRUPT, PENDING):
                    continue
                if status == UNTRACKED and not metadata_only:
                    self.entry(job)
                self._verify_count_receipt(job, spec)
            except (OSError, ValueError, TypeError):
                # An unavailable or invalid generation affects only this work.
                continue
            seen.add(key)
            keys.add((spec['author_id'], spec['work_id']))
        return keys

    def saved_work_keys_metadata(self):
        return self.saved_work_keys(metadata_only=True)

    def _verify_count_frames(self, path, spec, *, expected=None):
        match = re.fullmatch(r'frames/([a-f0-9]{32})/receipt[.]json', path or '')
        if match is None:
            raise ManagedUgoiraError()
        folder = self.frames.root / 'frames' / match[1]
        receipt = _read_bounded(folder / 'receipt.json', storage.MAX_RECEIPT_BYTES)
        checksum = digest(receipt)
        if ((expected is not None and checksum != expected)
                or _read_bounded(folder / storage.COMPLETION, storage.MAX_COMPLETION_BYTES)
                != storage._completion_bytes(match[1], checksum)):
            raise ManagedUgoiraError()
        inspection, metadata = storage._receipt_inspection(receipt)
        if (inspection.work_id != spec['work_id']
                or json.loads(metadata)['frames'] != spec['frames']):
            raise ManagedUgoiraError()
        expected_sizes = {frame.filename: frame.bytes_count for frame in inspection.frames}
        # Read the directory once. On Windows DirEntry uses the metadata
        # already returned by enumeration; no per-frame parent traversal.
        with os.scandir(folder) as entries:
            for entry in entries:
                length = expected_sizes.pop(entry.name, None)
                if length is None:
                    continue
                info = entry.stat(follow_symlinks=False)
                if (not stat.S_ISREG(info.st_mode)
                        or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or info.st_size != length):
                    raise ManagedUgoiraError()
        if expected_sizes:
            raise ManagedUgoiraError()

    def _verify_count_receipt(self, job, spec):
        output = spec['output']
        result = job.result or ''
        if job.kind != 'ugoira-' + output:
            raise ManagedUgoiraError()
        if output == 'frames':
            if not result.startswith('media/'):
                raise ManagedUgoiraError()
            self._verify_count_frames(result.removeprefix('media/'), spec)
            return
        token = _candidate(job)
        if output == 'mp4' and result == f'mp4s/{token}/receipt.json':
            folder, kind, complete = self.root / 'mp4s' / token, 'ugoira-mp4', _mp4_completion
        elif result == f'gifs/{token}/receipt.json':
            folder, kind, complete = self.root / 'gifs' / token, 'ugoira-gif', _gif_completion
        else:
            raise ManagedUgoiraError()
        receipt = _read_bounded(folder / 'receipt.json', MAX_INTENT_BYTES * 2)
        if _read_bounded(folder / storage.COMPLETION, 1024) != complete(token, receipt):
            raise ManagedUgoiraError()
        packet = json.loads(receipt, object_pairs_hook=_json_unique)
        if type(packet) is not dict or packet.get('request') != job.target_id:
            raise ManagedUgoiraError()
        source, checksum = packet.get('source_receipt'), packet.get('source_sha256')
        if type(checksum) is not str or re.fullmatch(r'[a-f0-9]{64}', checksum) is None:
            raise ManagedUgoiraError()
        self._verify_count_frames(source, spec, expected=checksum)
        if kind == 'ugoira-gif' and packet.get('kind') == 'ugoira-gif-reference':
            match = re.fullmatch(r'gifs/([a-f0-9]{32})/receipt[.]json', packet.get('gif_receipt') or '')
            if output != 'mp4' or packet.get('version') != 4 or match is None:
                raise ManagedUgoiraError()
            folder = self.root / 'gifs' / match[1]
            original = _read_bounded(folder / 'receipt.json', MAX_INTENT_BYTES)
            if (digest(original) != packet.get('gif_receipt_sha256')
                    or _read_bounded(folder / storage.COMPLETION, 1024) != _gif_completion(match[1], original)):
                raise ManagedUgoiraError()
            prior = json.loads(original, object_pairs_hook=_json_unique)
            if type(prior) is not dict or any(
                    prior.get(key) != packet.get(key) for key in ('source_receipt', 'source_sha256', 'gif_sha256')):
                raise ManagedUgoiraError()
            packet = prior
        if packet.get('kind') != kind:
            raise ManagedUgoiraError()
        media = folder / ('animation.mp4' if kind == 'ugoira-mp4' else 'animation.gif')
        _safe_path(media, file=True)
        if media.stat().st_size != packet.get('bytes'):
            raise ManagedUgoiraError()
        if kind == 'ugoira-mp4':
            _safe_path(folder / 'decoded_frames.zip', file=True)

    def playback(self,entry):
        from .saved_media_guard import require_ugoira_generation
        require_ugoira_generation(self, entry['job_id'], entry['proof']['receipt'])
        spec=entry['spec']
        if self.current(spec['work_id'],spec['output'])!=entry: raise ManagedUgoiraError()
        job=self.jobs.retained_job(entry['job_id'])
        if job is None or job.state!='done':raise ManagedUgoiraError()
        raw,manifest,output,inspection=self._load(job.target_id)
        from io import BytesIO
        import zipfile
        from PIL import Image
        images=[]
        def add(data,delay,mime='image/png'):
            images.append(dict(src='data:'+mime+';base64,'+base64.b64encode(data).decode(),delay=delay))
        result_folder=(self.root/entry.get('gif_receipt',entry['proof']['receipt'])).parent
        owner = getattr(self, 'author_storage', None)
        read = owner.media_reader('ugoira', entry) if owner else _read_bounded
        if entry['actual_output']=='gif':
            with Image.open(BytesIO(read(result_folder/'animation.gif',MAX_ARCHIVE_BYTES))) as gif:
                for index in range(gif.n_frames):
                    gif.seek(index)
                    png=BytesIO()
                    gif.convert('RGBA').save(png,format='PNG')
                    add(png.getvalue(),gif.info.get('duration',0))
        elif output=='mp4':
            if owner:
                read(result_folder/'animation.mp4',MAX_ARCHIVE_BYTES)
            packet=json.loads(_read_bounded(result_folder/'receipt.json',MAX_INTENT_BYTES*2))
            data=_read_bounded(result_folder/'decoded_frames.zip',MAX_ARCHIVE_BYTES)
            with zipfile.ZipFile(BytesIO(data)) as archive:
                for index in range(len(inspection.frames)):
                    add(archive.read(f'{index:06d}.png'),1000/packet['report']['fps'])
        else:
            source=self._find_source(job,inspection,lambda:None)
            folder=(self.frames.root/source.relative_receipt).parent
            for frame in inspection.frames:
                data=read(folder/frame.filename,storage.MAX_SINGLE_FRAME_BYTES)
                mime={'png':'image/png','webp':'image/webp'}.get(frame.filename.rsplit('.',1)[-1].lower(),'image/jpeg')
                add(data,frame.delay_ms,mime)
        if self.current(spec['work_id'],spec['output'])!=entry: raise ManagedUgoiraError()
        # Zero-delay GIF frames advance immediately; an all-zero animation is
        # displayed as a still, without inventing a replacement duration.
        return dict(frames=images,width=max(f.width for f in inspection.frames),height=max(f.height for f in inspection.frames),
                    duration_ms=sum(f['delay'] for f in images),source_duration_ms=inspection.duration_ms)
    def close(self,*,timeout=10):
        super().close(timeout=timeout)
        self.source.close()

def os_replace(source,target):
    import os
    _safe_path(source,file=True)
    os.replace(native_io_path(source),native_io_path(target))
