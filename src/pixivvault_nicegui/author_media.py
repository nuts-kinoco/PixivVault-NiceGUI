"""Author media admission over existing owners; no receipt is rewritten.

Bare illustration IDs preserve Phase9 ledgers. Novel/ugoira keys are namespaced.
The separate admission journal records revision + operation BEFORE enqueue and
binds success only to the exact accepted job's verified current receipt.
"""
from __future__ import annotations
from dataclasses import dataclass, field, replace
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from threading import RLock
from uuid import uuid4

from .account_scope import AccountMismatch, AccountScope, OwnedListing, require_same_account
from .author_download import Difference, decide_difference
from .retained_save import RetainedAlreadySaved, retained_save
from .job_service import UNFINISHED
from .fs_paths import native_io_path


def identifier(value):
    if type(value) is not str or re.fullmatch(r'[1-9][0-9]{0,19}', value) is None:
        raise ValueError('invalid media identifier')
    return value


def media_key(kind, work_id):
    identifier(work_id)
    if kind not in ('illustration', 'novel', 'ugoira'):
        raise ValueError('invalid author media kind')
    return work_id if kind == 'illustration' else kind + ':' + work_id


def split_media_key(key):
    if ':' not in key:
        return 'illustration', identifier(key)
    kind, wid = key.split(':', 1)
    if media_key(kind, wid) != key:
        raise ValueError('invalid media key')
    return kind, wid


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


@dataclass(frozen=True)
class AuthorMediaCandidate:
    kind: str
    work_id: str
    author_id: str
    update_date: str
    page_count: int
    title: str
    difference: Difference
    output_format: str = ''
    prior_token: str | None = field(default=None, repr=False)
    payload: object = field(default=None, repr=False)
    work_type: int = 0
    # A per-author UI preview may be invalidated by another client's CAS
    # update. Explicit one-shot target overrides leave this fence unset.
    author_setting_revision: int | None = field(default=None, repr=False, compare=False)
    author_setting_target: str | None = field(default=None, repr=False, compare=False)
    account_id: str | None = field(default=None, repr=False, compare=False)
    unavailable: bool = field(default=False, repr=False, compare=False)

    @property
    def key(self):
        return media_key(self.kind, self.work_id)

    @property
    def eligible(self):
        return not self.unavailable and self.difference in (Difference.NEW, Difference.UPDATED, Difference.RESTORED, Difference.MISSING)

    def deferred_work(self):
        return dict(id=self.key, update_date=self.update_date, page_count=self.page_count,
                    type=self.work_type)

    def admission(self):
        return dict(kind=self.kind, work_id=self.work_id, author_id=self.author_id,
                    update_date=self.update_date, output_format=self.output_format,
                    prior_token=self.prior_token, page_count=self.page_count, work_type=self.work_type,
                    ugoira_spec=sha256(canonical(self.payload.spec).encode()).hexdigest() if self.kind=='ugoira' and self.payload is not None else None,
                    source_pin=self.payload.intent.expected_source_sha256 if self.kind == 'novel'
                    and self.payload is not None else None)


@dataclass(frozen=True)
class AuthorTargetSetting:
    author_id: str
    target_type: str | None
    revision: int


class AuthorTargetChanged(ValueError):
    """A preview's author policy revision is no longer current."""


class AuthorZipSettingChanged(ValueError):
    """The ZIP policy was changed after this client loaded its revision."""


class AuthorMediaService:
    """Synchronous adapter. Call from a worker thread; ownership stays in services.

    Construct only after all media owners. Root is already managed and locked
    by the static owner. Each journal connection is short-lived and FULL sync.
    """
    def __init__(self, services):
        from .managed_downloads import _safe_path
        self.services = services
        self.lock = RLock()
        self.closed = False
        self.reconcile_errors = {}
        self.path = Path(services.managed_downloads.root) / 'author-media.sqlite3'
        _safe_path(self.path, file=True)
        with self._db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS admissions(operation_id TEXT PRIMARY KEY, media_key TEXT NOT NULL, spec TEXT NOT NULL, job_id TEXT, fingerprint TEXT, proof TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS author_targets(author_id TEXT PRIMARY KEY, target_type TEXT, revision INTEGER NOT NULL)')

    @contextmanager
    def _db(self):
        from .managed_downloads import _safe_path
        _safe_path(self.path, file=True)
        for suffix in ('-journal','-wal','-shm'):
            _safe_path(Path(str(self.path)+suffix), file=True)
        db = sqlite3.connect(native_io_path(self.path), timeout=30)
        db.execute('PRAGMA synchronous=FULL')
        try:
            with db:
                yield db
        finally:
            db.close()

    def _open(self):
        if self.closed or self.services.closing:
            raise RuntimeError('author media service unavailable')

    def author_target(self, author_id):
        identifier(author_id)
        with self.lock:
            self._open()
            with self._db() as db:
                row=db.execute('SELECT target_type,revision FROM author_targets WHERE author_id=?',(author_id,)).fetchone()
            if row is None:
                return AuthorTargetSetting(author_id,None,0)
            if row[0] not in (None,'both','illust','novel') or type(row[1]) is not int or row[1]<1:
                raise ValueError('invalid saved author target')
            return AuthorTargetSetting(author_id,*row)

    def resolve_author_target(self, author_id):
        return self.author_target(author_id).target_type or 'both'

    def configure_author_target(self, author_id, target_type, *, expected_revision):
        identifier(author_id)
        if target_type not in (None,'both','illust','novel') or type(expected_revision) is not int or expected_revision<0:
            raise ValueError('invalid author target setting')
        with self.lock:
            self._open()
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                row=db.execute('SELECT revision FROM author_targets WHERE author_id=?',(author_id,)).fetchone()
                revision=row[0] if row else 0
                if revision!=expected_revision:
                    raise ValueError('author target changed in another client; reload')
                next_revision=revision+1
                # Retain the row on clear, preventing stale revision-zero ABA.
                db.execute('INSERT INTO author_targets(author_id,target_type,revision) VALUES(?,?,?) ON CONFLICT(author_id) DO UPDATE SET target_type=excluded.target_type,revision=excluded.revision',
                           (author_id,target_type,next_revision))
            return AuthorTargetSetting(author_id,target_type,next_revision)

    def enable_zip_settings(self):
        with self.lock,self._db() as db:
            if 'auto_zip' not in {row[1] for row in db.execute('PRAGMA table_info(author_targets)')}:
                db.execute('ALTER TABLE author_targets ADD COLUMN auto_zip INTEGER')

    def author_zip_setting(self,author_id):
        identifier(author_id)
        with self.lock,self._db() as db:
            row=db.execute('SELECT auto_zip FROM author_targets WHERE author_id=?',(author_id,)).fetchone()
            value=None if row is None else row[0]
            if value not in (None,0,1):raise ValueError('invalid ZIP setting')
            return None if value is None else bool(value)

    def configure_author_zip(self,author_id,enabled,*,expected_revision):
        identifier(author_id)
        if enabled is not None and type(enabled) is not bool:raise ValueError('invalid ZIP setting')
        with self.lock,self._db() as db:
            self._open();db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT revision FROM author_targets WHERE author_id=?',(author_id,)).fetchone()
            revision=row[0] if row else 0
            if revision!=expected_revision:raise AuthorZipSettingChanged('author settings changed; reload')
            db.execute('INSERT INTO author_targets(author_id,target_type,revision,auto_zip) VALUES(?,NULL,?,?) ON CONFLICT(author_id) DO UPDATE SET revision=excluded.revision,auto_zip=excluded.auto_zip',(author_id,revision+1,None if enabled is None else int(enabled)))
            return revision+1

    def owner_jobs(self, kind):
        """The durable JobService that owns this media kind (read-only use by the batch engine)."""
        return self._owner_jobs(kind)

    def _owner_jobs(self, kind):
        owner = self.services.static_jobs if kind == 'illustration' else (
            self.services.novel_jobs.jobs if kind == 'novel' else self.services.ugoira.jobs)
        return owner

    def _proof(self, kind, wid, fmt):
        s = self.services
        if kind == 'illustration':
            value = s.managed_downloads.verified_saved_receipt(wid)
            if value is None:
                return None
            relative, receipt, digest, date, fingerprint = value
            return dict(receipt=relative, sha256=digest, fingerprint=fingerprint)
        if kind == 'novel':
            value = s.novel_jobs.current(wid, fmt)
            return None if value is None else dict(receipt=value.relative_receipt, sha256=value.receipt_sha256)
        value = s.ugoira.current(wid, fmt)
        return None if value is None else dict(value['proof'])

    def _date(self, key, proof):
        if proof is None:
            return None
        with self._db() as db:
            rows = db.execute('SELECT spec,proof FROM admissions WHERE media_key=? AND proof IS NOT NULL', (key,)).fetchall()
        for spec, known in rows:
            if json.loads(known) == proof:
                return json.loads(spec)['update_date']
        return None

    def preview(self, author_id, target_type=None, *, novel_format='EPUB', ugoira_format='gif',
                new_only=False, expected_account=None):
        return self.preview_owned(author_id, target_type, novel_format=novel_format,
                                  ugoira_format=ugoira_format, new_only=new_only,
                                  expected_account=expected_account).rows

    def preview_owned(self, author_id, target_type=None, *, expected_account=None,
                      novel_format='EPUB', ugoira_format='gif', new_only=False) -> OwnedListing:
        self._open()
        identifier(author_id)
        setting = None
        if target_type is None:
            setting = self.author_target(author_id)
            target_type = setting.target_type or 'both'
        if target_type not in ('both', 'illust', 'novel') or novel_format not in ('TXT','EPUB','BOTH') or ugoira_format not in ('gif','mp4','frames'):
            raise ValueError('invalid author media selection')
        if type(new_only) is not bool:raise ValueError('invalid new-only selection')
        s = self.services
        reader = s.live_client
        scope = AccountScope(reader.verify_identity(), reader)
        account = scope.account_id
        if expected_account is not None:
            require_same_account(expected_account, account)
        scope.verify_current(s)
        self.reconcile(author_id=author_id, scope=scope)
        scope.verify_current(s)
        output = []
        bridge = getattr(s,'legacy_author_bridge',None)
        legacy_known = bridge.observe_author(author_id, ()).saved if new_only and bridge is not None else {}
        def retained_artwork_matches(row, date, *, allow_archive_only=True):
            return retained_save(s, 'illustration', identifier(row['id']), author_id,
                                 page_count=row.get('page_count'), illustration_type=row.get('type'),
                                 update_date=date, allow_archive_only=allow_archive_only) is not None

        def known(row):
            wid = identifier(row['id'])
            date = row.get('update_date')
            if not date:return False
            if row.get('type') == 'novel':
                proof = self._proof('novel',wid,novel_format)
                # A historical novel can suppress its own duplicate, but absent
                # historical revision must not end the remote inventory scan.
                return proof is not None and self._date(media_key('novel',wid),proof) == date
            if row.get('type') == 2:
                proof = self._proof('ugoira',wid,ugoira_format)
                return ((proof is not None and self._date(media_key('ugoira',wid),proof) == date)
                        or (proof is None and retained_save(s, 'ugoira', wid, author_id,
                                                            output_format=ugoira_format, update_date=date) is not None))
            current = (getattr(s.managed_downloads, 'saved_receipt_for_diff', None) or s.managed_downloads.verified_saved_receipt)(wid)
            old = legacy_known.get(wid)
            return ((current is not None and (len(current) < 6 or current[5]) and current[3] == date) or
                    (current is None and old is not None and not old.deleted and old.files_present is True and old.update_date == date) or
                    (current is None and old is None and retained_artwork_matches(row, date, allow_archive_only=False)))
        if target_type in ('both','illust'):
            scope.verify_current(s)
            with_unavailable = getattr(reader, 'get_author_artworks_with_unavailable', None)
            if new_only:
                works = (with_unavailable(author_id, early_exit_checker=known)
                         if with_unavailable is not None
                         else reader.get_user_works(author_id, early_exit_checker=known))
            else:
                works = (with_unavailable or reader.get_author_artworks_complete)(author_id)
            scope.verify_current(s)
            bridge = getattr(s,'legacy_author_bridge',None)
            legacy = {}
            if bridge is not None:
                bridge.assert_source_unchanged()
                legacy = legacy_known if new_only else bridge.observe_author(author_id,works).saved
            for work in works:
                if work.get('is_masked', False) is not False:
                    work = dict(work, type=work.get('type', 0), page_count=work.get('page_count', 1))
                if work['user_id'] != author_id or type(work['type']) is not int or work['type'] not in (0,1,2):
                    raise ValueError('complete author identity changed')
                wid = identifier(work['id'])
                if work.get('is_masked', False) is not False:
                    # An inaccessible work still belongs to the inventory. It is
                    # listed as undecided and is never eligible for saving.
                    output.append(AuthorMediaCandidate('illustration',wid,author_id,'',work['page_count'],wid,
                        Difference.UNKNOWN,work_type=work['type'],account_id=account,unavailable=True))
                    continue
                date = work.get('update_date') or ''
                kind = 'ugoira' if work['type'] == 2 else 'illustration'
                payload, prior, fmt = None, None, ''
                if kind == 'illustration':
                    current = (getattr(s.managed_downloads, 'saved_receipt_for_diff', None) or s.managed_downloads.verified_saved_receipt)(wid)
                    old = legacy.get(wid) if current is None else None
                    prior = None if current is None else current[2]
                    if current is not None and len(current) > 5 and current[5] is False and date:
                        difference = Difference.MISSING
                    else:
                        difference = decide_difference(saved=current is not None or old is not None,
                            remote_update_date=date,
                            saved_update_date=current[3] if current else old.update_date if old else None,
                            deleted=old.deleted if old else False,
                            files_present=True if current else old.files_present if old else None)
                    storage = getattr(s.managed_downloads, 'author_storage', None)
                    if current is None and old is None:
                        if retained_artwork_matches(work, date):
                            difference = Difference.SKIPPED
                        elif storage:
                            difference = storage.existing(author_id, wid, work.get('title'), work['page_count'])
                    payload = dict(work, expected_relative_receipt=current[0] if current else None,
                                   expected_receipt_sha256=prior)
                elif getattr(s,'ugoira',None) is not None:
                    fmt = ugoira_format
                    # The listing already supplies the revision. Work details do not
                    # carry updateDate; the manifest is read once, on admission.
                    proof = self._proof(kind,wid,fmt)
                    prior = canonical(proof) if proof else None
                    difference = decide_difference(saved=proof is not None, remote_update_date=date,
                        saved_update_date=self._date(media_key(kind,wid),proof), files_present=True if proof else None)
                    if date and proof is None and retained_save(s, kind, wid, author_id,
                                                         output_format=fmt, update_date=date) is not None:
                        difference = Difference.SKIPPED
                else:
                    difference = Difference.UNKNOWN
                if not date and difference != Difference.SKIPPED:
                    difference = Difference.UNKNOWN
                output.append(AuthorMediaCandidate(kind,wid,author_id,date,work['page_count'],work.get('title') or wid,
                    difference,fmt,prior,payload,work['type'],account_id=account))
        if target_type in ('both','novel'):
            # Complete profile listing is required even when novel storage is
            # disabled: a missing owner is explicit UNKNOWN, not silent loss.
            scope.verify_current(s)
            novels = reader.get_user_novels(author_id,early_exit_checker=known if new_only else None)
            scope.verify_current(s)
            for row in novels:
                wid = identifier(row['id'])
                if row['user_id'] != author_id:
                    raise ValueError('complete author identity changed')
                if row.get('is_masked', False) is not False:
                    output.append(AuthorMediaCandidate('novel',wid,author_id,'',1,wid,Difference.UNKNOWN,
                                                       novel_format,account_id=account,unavailable=True))
                    continue
                if getattr(s,'novel_jobs',None) is None:
                    output.append(AuthorMediaCandidate('novel',wid,author_id,'',1,wid,Difference.UNKNOWN,
                                                       novel_format,account_id=account))
                    continue
                # The text is read and pinned on admission, never for a mere diff.
                date = row.get('update_date') or ''
                proof = self._proof('novel',wid,novel_format)
                difference = decide_difference(saved=proof is not None,remote_update_date=date,
                    saved_update_date=self._date(media_key('novel',wid),proof),files_present=True if proof else None)
                if not date:
                    difference = Difference.UNKNOWN
                elif proof is None and retained_save(s, 'novel', wid, author_id,
                                                   output_format=novel_format) is not None:
                    difference = Difference.SKIPPED
                output.append(AuthorMediaCandidate('novel',wid,author_id,date,1,row.get('title') or wid,difference,novel_format,
                    canonical(proof) if proof else None,account_id=account))
        if setting is not None:
            if self.author_target(author_id) != setting:
                raise AuthorTargetChanged('author settings changed; preview again')
            output = [replace(candidate, author_setting_revision=setting.revision,
                              author_setting_target=setting.target_type) for candidate in output]
        scope.verify_current(s)
        return OwnedListing(scope, author_id, target_type, tuple(output))

    def _refresh_candidate(self, candidate, reader):
        """Revalidate one frozen item, never repeat a full author crawl per item."""
        s=self.services
        kind,wid,aid=candidate.kind,candidate.work_id,candidate.author_id
        if kind=='illustration':
            revision=reader.get_artwork_update_revision(wid,aid)
            if (revision['work_id']!=wid or revision['author_id']!=aid
                    or revision['illustration_type']!=candidate.work_type
                    or revision['page_count']!=candidate.page_count):
                raise ValueError('author revision identity changed')
            current=(getattr(s.managed_downloads, 'saved_receipt_for_diff', None) or s.managed_downloads.verified_saved_receipt)(wid)
            return replace(candidate,update_date=revision['update_date'],
                prior_token=current[2] if current else None,
                payload=dict(candidate.payload,expected_relative_receipt=current[0] if current else None))
        proof=self._proof(kind,wid,candidate.output_format)
        prior=canonical(proof) if proof else None
        if kind=='ugoira':
            selection=s.ugoira.preview(wid,aid,candidate.output_format, listing_revision=candidate.update_date)
            return replace(candidate,payload=selection,prior_token=prior,
                           update_date=selection.spec.get('update_date') or candidate.update_date)
        from .novel_save_presentation import NovelSavePresentation
        body=s.novel_fixture_source.fetch_selected(wid,aid)
        selection=NovelSavePresentation(s).preview_author_body(wid,aid,candidate.output_format,body)
        return replace(candidate,payload=selection,prior_token=prior,
                       update_date=body.get('updateDate') or candidate.update_date)

    def _existing_admission(self, candidate, operation_id, spec, jobs):
        with self._db() as db:
            row = db.execute('SELECT spec FROM admissions WHERE operation_id=?', (operation_id,)).fetchone()
        if row is not None and row[0] != spec:
            raise ValueError('author operation replay differs')
        existing = next((job for job in jobs.snapshot() if operation_id in jobs.operation_ids(job.job_id)), None)
        if existing is not None:
            return existing, False, self._bind(candidate, operation_id, existing)
        return None

    def _check_admission_setting(self, candidate):
        if candidate.author_setting_revision is None:
            return
        if (type(candidate.author_setting_revision) is not int
                or candidate.author_setting_revision < 0
                or candidate.author_setting_target not in (None, 'both', 'illust', 'novel')):
            raise ValueError('invalid author setting fence')
        current = self.author_target(candidate.author_id)
        if (current.revision, current.target_type) != (candidate.author_setting_revision, candidate.author_setting_target):
            raise AuthorTargetChanged('author settings changed; preview again')

    def enqueue(self, candidate, operation_id, *, origin='follow', max_items=50):
        from contextlib import nullcontext
        from .request_policy import request_checkpoint
        if type(candidate) is not AuthorMediaCandidate or not candidate.eligible or origin not in ('id', 'follow'):
            raise ValueError('unaccepted author media candidate')
        identifier(candidate.author_id)
        if type(operation_id) is not str or re.fullmatch(r'[a-f0-9]{32}', operation_id) is None:
            raise ValueError('invalid author operation')
        s = self.services
        reader = s.live_client
        scope = AccountScope(candidate.account_id, reader) if candidate.account_id is not None else None
        spec = canonical(candidate.admission())

        # Replays need no GET and stay valid after settings have changed.
        with self.lock:
            self._open()
            if scope is not None:
                scope.verify_current(s)
            jobs = self._owner_jobs(candidate.kind)
            existing = self._existing_admission(candidate, operation_id, spec, jobs)
            if existing is not None:
                return existing
            self._check_admission_setting(candidate)
            if sum(j.state in UNFINISHED for j in s.jobs.snapshot()) >= max_items:
                raise RuntimeError('managed aggregate queue capacity reached')

        match = self._refresh_candidate(candidate, reader)
        # Detail pins exist only after this read. The admitted job owns them.
        if match is None:
            raise ValueError('author selection revision changed')
        checked = match if candidate.payload is not None else replace(match, payload=None)
        if not match.eligible or canonical(checked.admission()) != spec:
            raise ValueError('author selection revision changed')
        record = None
        if candidate.kind == 'illustration':
            record = reader.get_artwork_download_record(candidate.work_id)
            if (record.author_id != candidate.author_id or record.illustration_type != candidate.work_type
                    or record.page_count != candidate.page_count or not record.page_count_known):
                raise ValueError('author detail changed')
        novel_gate_checked = (s._check_novel_admission_outside_lock(operation_id)
                              if candidate.kind == 'novel' else False)
        request_checkpoint()
        with getattr(s, '_media_admission_lock', nullcontext()), self.lock:
            self._open()
            # Reject any proof revoked during the reads or the local admission.
            if s.live_client is not reader:
                raise AccountMismatch()
            if scope is not None:
                scope.verify_current(s)
            existing = self._existing_admission(candidate, operation_id, spec, jobs)
            if existing is not None:
                return existing
            self._check_admission_setting(candidate)
            if sum(j.state in UNFINISHED for j in s.jobs.snapshot()) >= max_items:
                raise RuntimeError('managed aggregate queue capacity reached')
            return self._commit_admission(candidate, operation_id, spec, jobs, match, record, scope, origin,
                                          novel_gate_checked=novel_gate_checked)

    def _commit_admission(self, candidate, operation_id, spec, jobs, match, record, scope, origin,
                          *, novel_gate_checked=False):
        from .managed_download_requests import ManagedAuthorIntent
        s = self.services
        if match.prior_token is None and retained_save(s, match.kind, match.work_id, match.author_id,
                page_count=match.page_count, illustration_type=match.work_type,
                output_format=match.output_format, update_date=match.update_date) is not None:
            raise RetainedAlreadySaved()
        with self._db() as db:
            db.execute('INSERT OR IGNORE INTO admissions(operation_id,media_key,spec) VALUES(?,?,?)',
                       (operation_id, candidate.key, spec))
        before = {job.job_id for job in jobs.snapshot()}
        if scope is not None:
            scope.verify_current(s)
        if candidate.kind == 'illustration':
            owner = uuid4().hex
            with s.managed_downloads.work_lock(candidate.work_id):
                current = (getattr(s.managed_downloads, 'saved_receipt_for_diff', None) or s.managed_downloads.verified_saved_receipt)(candidate.work_id)
                if (current[2] if current else None) != candidate.prior_token:
                    raise ValueError('author receipt changed')
                if scope is not None:
                    scope.verify_current(s)
                try:
                    (record,) = s.remember_managed_author_batch(owner, (record,))
                    intent = ManagedAuthorIntent(record, origin, candidate.update_date, candidate.prior_token,
                        'updated' if candidate.prior_token else 'new', match.payload['expected_relative_receipt'])
                    job, _ = s.enqueue_managed_download(intent, operation_id, owner=owner, return_created=True)
                finally:
                    s.release_managed_owner(owner)
        elif candidate.kind == 'novel':
            job = s._enqueue_novel_export_locked(match.payload.intent, operation_id, novel_gate_checked)
        else:
            job = s.ugoira.enqueue_selection(match.payload, operation_id)
        return job, job.job_id not in before, self._bind(candidate, operation_id, job)

    def forget_admissions(self, operation_ids):
        """Drop journal rows of retired static (illustration) operations; return how many.

        Their jobs and receipts-of-record are gone from JobService, so the rows can no
        longer bind to anything, yet they still consume journal space.
        Novel/ugoira rows are never touched: their owners keep their ledgers.
        """
        ids = [op for op in operation_ids if type(op) is str and re.fullmatch(r'[a-f0-9]{32}', op)]
        removed = 0
        with self.lock, self._db() as db:
            for op in ids:
                removed += db.execute("DELETE FROM admissions WHERE operation_id=? AND media_key NOT LIKE '%:%'",
                                      (op,)).rowcount
        return removed

    def _bind(self,candidate,operation,job):
        with self._db() as db:
            row=db.execute('SELECT spec FROM admissions WHERE operation_id=?',(operation,)).fetchone()
            if row is None:
                raise ValueError('missing author admission')
            fingerprint=sha256((job.job_id+'\0'+row[0]).encode()).hexdigest()
            db.execute('UPDATE admissions SET job_id=?,fingerprint=? WHERE operation_id=?',
                       (job.job_id,fingerprint,operation))
        return fingerprint

    @staticmethod
    def _spec_pairs(pairs):
        value={}
        for name,item in pairs:
            if name in value:raise ValueError('duplicate author spec key')
            value[name]=item
        return value

    @staticmethod
    def _projection_spec(raw,key):
        spec=json.loads(raw,object_pairs_hook=AuthorMediaService._spec_pairs)
        kind,wid=split_media_key(key)
        if (type(spec) is not dict or spec.get('kind')!=kind or spec.get('work_id')!=wid
                or type(spec.get('output_format')) is not str):raise ValueError('invalid author projection spec')
        identifier(spec.get('author_id'))
        return spec,kind,wid

    def _reconcile_error(self,op,aid,phase,error):
        safe_op=(op if type(op) is str and re.fullmatch(r'[a-f0-9]{32}',op)
                 else 'invalid-operation-'+sha256(str(op).encode('utf-8',errors='replace')).hexdigest()[:16])
        value=dict(author_id=aid,phase=phase,error_type=type(error).__name__)
        if self.reconcile_errors.get(safe_op)!=value:
            import logging
            logging.getLogger(__name__).warning('author reconciliation unavailable %s: %s/%s',safe_op,phase,value['error_type'])
        self.reconcile_errors[safe_op]=value

    def projection_unresolved_authors(self,author_id=None):
        values=tuple(self.reconcile_errors.copy().values())
        known={v['author_id'] for v in values if v['author_id'] is not None
               and (author_id is None or v['author_id']==author_id)}
        return known,any(v['author_id'] is None for v in values)

    def reconcile_status_messages(self):
        reasons={'invalid_spec':'受付情報の形式または対象が一致しません',
                 'binding':'保存された受付結合が一致しません',
                 'source_verification':'受付に対応する保存元を確認できません',
                 'journal_write':'受付結合の保存に失敗しました'}
        return tuple('作者受付 '+op+'：'+reasons.get(v['phase'],reasons['invalid_spec'])
                     for op,v in self.reconcile_errors.copy().items())

    def reconcile(self, expected=None, *, author_id=None, scope: AccountScope | None = None,
                  include_retained=False):
        """Return (verified fingerprint by media key, op->job, op->fingerprint).

        Recover enqueue/bind crashes from the durable job's operation history.
        Account-triggered recovery also requires the preview's current reader.
        Local projection recovery uses the admitted operation and its verified receipt.
        """
        with self.lock:
            self._open()
            if scope is not None:
                scope.verify_current(self.services)
            proofs,operations,fingerprints={},{},{}
            accepted_by_kind = {}
            with self._db() as db:
                rows=db.execute('SELECT operation_id,media_key,spec,job_id,fingerprint,proof FROM admissions').fetchall()
            for op,key,raw,jid,fp,known in rows:
                aid=None;phase='invalid_spec'
                try:
                    # A parseable author hint scopes a malformed row; unknown
                    # ownership is retained as unknown, never inferred absent.
                    try:
                        hint=json.loads(raw,object_pairs_hook=self._spec_pairs)
                        if type(hint) is dict:aid=identifier(hint.get('author_id'))
                    except (ValueError,TypeError,RecursionError):pass
                    if jid is not None and fp is not None:
                        phase='binding'
                        if (type(jid) is not str or re.fullmatch(r'[a-f0-9]{32}',jid) is None
                                or type(raw) is not str or fp!=sha256((jid+'\0'+raw).encode()).hexdigest()):
                            aid=None  # changed raw metadata cannot assert its former author
                            raise ValueError('author admission binding changed')
                    phase='invalid_spec'
                    spec,kind,wid=self._projection_spec(raw,key)
                    aid=spec['author_id']
                    if author_id is not None and aid!=author_id:
                        old=self.reconcile_errors.get(op)
                        if old is not None and old['phase']=='invalid_spec':self.reconcile_errors.pop(op,None)
                        continue
                    phase='binding'
                    jobs=self._owner_jobs(kind)
                    job=next((j for j in jobs.snapshot() if op in jobs.operation_ids(j.job_id)),None)
                    if job is None and include_retained and hasattr(jobs, 'accepted_operations'):
                        if kind not in accepted_by_kind:
                            accepted_by_kind[kind] = {operation: job_id for operation, job_id, *_ in
                                                      jobs.accepted_operations()}
                        job_id = accepted_by_kind[kind].get(op)
                        if job_id is not None:
                            job = jobs.retained_job(job_id)
                    if job is None:
                        self.reconcile_errors.pop(op,None)
                        continue
                    expected_fp=sha256((job.job_id+'\0'+raw).encode()).hexdigest()
                    if (jid is not None and jid!=job.job_id) or (fp is not None and fp!=expected_fp):
                        aid=None
                        raise ValueError('author admission binding changed')
                    phase='source_verification'
                    proof=self._proof(kind,wid,spec['output_format']) if job.state=='done' else None
                    valid=proof is not None and proof['receipt']==job.result
                    if kind=='ugoira':valid=valid and proof['job_id']==job.job_id
                    phase='journal_write'
                    next_proof = canonical(proof) if valid else known
                    if (job.job_id, expected_fp, next_proof) != (jid, fp, known):
                        if scope is not None:
                            scope.verify_current(self.services)
                        with self._db() as db:
                            db.execute('UPDATE admissions SET job_id=?,fingerprint=?,proof=? WHERE operation_id=?',
                                       (job.job_id, expected_fp, next_proof, op))
                    # Publish reconciliation evidence only after the owned
                    # journal commit, preserving the durable-bind boundary.
                    operations[op]=job.job_id;fingerprints[op]=expected_fp
                    if valid and (expected is None or expected_fp in expected.get(key,())):proofs[key]=expected_fp
                    self.reconcile_errors.pop(op,None)
                except AccountMismatch:
                    raise
                except Exception as error:
                    self._reconcile_error(op,aid,phase,error)
            return proofs,operations,fingerprints

    def completed_projection_sources(self):
        """Only durable admissions with current verified receipts."""
        return self._completed_projection_sources()

    def completed_projection_sources_for_author(self, author_id):
        return self._completed_projection_sources(identifier(author_id))

    def _completed_projection_sources(self, author_id=None):
        result=[]
        with self.lock:
            proofs,operations,_=self.reconcile(author_id=author_id)
            with self._db() as db:
                rows=db.execute('SELECT operation_id,media_key,spec,fingerprint,proof FROM admissions').fetchall()
            for op,key,raw,fp,known in rows:
                if op not in operations or not fp or not known or proofs.get(key)!=fp:continue
                aid=None
                try:
                    spec,kind,wid=self._projection_spec(raw,key);aid=spec['author_id']
                    if author_id is not None and aid!=author_id:continue
                    result.append(dict(kind=kind,work_id=wid,author_id=aid,
                                       format=spec['output_format'],proof=json.loads(known)))
                except Exception as error:self._reconcile_error(op,aid,'invalid_spec',error)
        return tuple(result)

    def close(self):
        with self.lock:
            self.closed=True
