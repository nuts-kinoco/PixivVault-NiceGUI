"""Explicit managed discovery ledger and original four-source candidate pipeline.

No ambient database, client, account discovery or network call at construction.
The caller owns the GET reader and supplies already accepted following/saved
snapshots. All learning SQL, cursor rotation and source reads serialize on the
existing FIFO learning worker; accepted judgments retain its CAS/Undo contract.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from copy import deepcopy
from dataclasses import replace
from .acquisition_stop import stop_code
from .learning_prefetch import peek_learning_image
from .discovery_sidecars import BY_DIRECTORY
from .learning_service import LearningService, notify_shadow, shadow_judgments
from .legacy.database import normalize_tag
from .bookmark_remote_adapter import RemoteBookmark, positive_id, thumbnail_url
from . import discovery_engine, discovery_ranking

SOURCES = ('following', 'ranking', 'related_author', 'tag_search')
TREND_MIN_JUDGMENTS = 20

@dataclass(frozen=True)
class DiscoveryBatch:
    artworks: tuple
    records: tuple
    frames: dict
    succeeded: tuple
    failed: tuple
    descriptions: dict | None = None
    @property
    def nothing_and_failed(self): return not self.artworks and bool(self.failed)

class _SourceDatabase:
    def __init__(self, db, following, saved, preferences):
        self.db, self.following, self.saved, self.preferences = db, following, saved, preferences
    def __getattr__(self, name): return getattr(self.db, name)
    def get_following_users(self, **kwargs): return deepcopy(self.following)
    def get_discovery_preferences(self): return self.preferences()
    def get_work(self, work_id):
        return {'work_id': work_id} if str(work_id) in self.saved else self.db.get_work(work_id)

class _Reader:
    """Original lane names are advisory; bounded reader owns actual admission."""
    def __init__(self, reader, is_current=None):
        self.reader = reader
        self.is_current = is_current
        self.stopped = False
        self.acquisition_stop = None
    def __getattr__(self, name):
        target = getattr(self.reader, "search_recommendation_illusts" if name == "search_illusts" and hasattr(self.reader, "search_recommendation_illusts") else name)
        def checkpoint():
            if self.stopped or (self.is_current is not None and not self.is_current()):
                self.stopped = True
                raise discovery_engine.DiscoveryAcquisitionStopped('discovery acquisition stopped')

        def call(*args, **kwargs):
            from .request_policy import lane_scope, request_scope
            checkpoint()
            lane = kwargs.pop('lane', None)
            # The transport can translate a checkpoint error. Once stopped,
            # this reader must hand off even if a new view has since attached.
            try:
                with lane_scope(lane), request_scope(checkpoint=checkpoint, wait_for_local_read_gate=True):
                    result = target(*args, **kwargs)
            except Exception as exc:
                if stop_code(exc):
                    # A failed source is skippable; a gate refusal is not.
                    self.stopped = True
                    self.acquisition_stop = exc
                if self.stopped and not isinstance(exc, discovery_engine.DiscoveryAcquisitionStopped):
                    raise discovery_engine.DiscoveryAcquisitionStopped('discovery acquisition stopped') from exc
                raise
            if self.stopped:
                checkpoint()
            return result
        return call

class DiscoveryLearningService(LearningService):
    marker_name = '.pixivvault-managed-discovery.json'
    def __init__(self, root, reader, *, following=None, saved_ids=(), seed_readonly_db=None, tagger=None, local_image=None, saved_works=None, image_token=None, local_saved_ids=None, shadow_observer=None, yield_when=None):
        super().__init__(root, (), shadow_observer=shadow_observer)
        if reader is None: raise ValueError('explicit discovery reader required')
        self._marker = {'format':'pixivvault-nicegui-managed-discovery-v1', 'database':'learning.sqlite3'}
        self.reader = reader
        self.tagger, self.local_image, self.saved_works = tagger, local_image, saved_works
        self.local_tag_view = None
        if tagger is not None and local_image is not None and saved_works is not None:
            from .local_tag_view import LocalTagView
            self.local_tag_view = LocalTagView(tagger, local_image, saved_works,
                local_saved_ids or (lambda: self.saved_ids() if callable(self.saved_ids) else self.saved_ids),
                image_token=image_token, yield_when=yield_when)
        self._seed_executor = self.local_tag_view._executor if self.local_tag_view else None
        self.following = following
        self.saved_ids = saved_ids
        self.seed_readonly_db = seed_readonly_db
        self._seed_saved = frozenset()
        self._seed_known = frozenset()
        self._seed_population_size = 0
        self._legacy_history = {}
        self._candidates = {}
        self._candidate_media = {}
        self._loaded = False
        self.frames = {}
        self._candidate_fetch_future = None
        self._candidate_fetch_claims = []
        self._initial_task = None
        self._initial_claims = []
        self._initial_finished = False
        self.initial_load_status = "idle"

    def _validate_sidecar(self, entry):
        spec = BY_DIRECTORY.get(entry.name)
        if spec is None:
            return False
        spec.validate(entry)
        return True

    def _database(self):
        db = super()._database()
        if not self._loaded:
            with db._transaction() as conn:
                conn.execute('CREATE TABLE IF NOT EXISTS managed_discovery_candidate (work_id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_local_seed'").fetchone():
                    # Pre-release histories may already contain indistinguishable inferred tags; these are retained.
                    conn.execute('DROP TABLE managed_local_seed')
                    conn.execute('DELETE FROM managed_discovery_candidate WHERE work_id NOT IN (SELECT work_id FROM discovery_swipe_history)')
                    conn.execute("DELETE FROM settings WHERE key='discovery_search_cursor'")
            from .discovery_seed import seed_once
            seed=seed_once(db,self.seed_readonly_db)
            self.view_history_includes_legacy = seed is not None
            self._seed_saved=frozenset(seed['saved_ids']) if seed else frozenset()
            self._seed_known=frozenset(seed['known_ids']) if seed else frozenset()
            self._seed_population_size=seed['population_size'] if seed else 0
            for row in db.conn.execute('SELECT payload FROM managed_discovery_legacy_history ORDER BY rowid'):
                candidate=json.loads(row[0])
                self._legacy_history[candidate['work_id']]=candidate
                self._metadata[candidate['work_id']]={'tags':candidate['tags'],'author_id':candidate['author_id'],
                    'author_name':candidate['author_name'],'source':candidate['source'],'thumbnail_url':candidate['thumbnail_url']}
                try:record=self._record_for(candidate)
                except (ValueError,TypeError):pass
                else:self._accept_metadata(candidate, copy=False, rebuild_artworks=False, record=record)
            rows = db.conn.execute('SELECT payload FROM managed_discovery_candidate ORDER BY rowid').fetchall()
            for row in rows:
                candidate = json.loads(row[0])
                self._accept_metadata(candidate, copy=False, rebuild_artworks=False)
            self.artworks = tuple(artwork for _, artwork in self._candidate_media.values())
            self._loaded = True
        return db

    @property
    def _seed_future(self):
        return self.local_tag_view._future if self.local_tag_view is not None else None

    def refresh_saved_seeds(self):
        if self.local_tag_view is None:
            raise RuntimeError('local seed unavailable')
        return self.local_tag_view.refresh_async()

    def _effective_preferences(self, db, snapshot=None):
        base = db.get_discovery_preferences()
        return self.local_tag_view.merge_preferences(base, snapshot) if self.local_tag_view else base

    def _rank(self, db, candidates, snapshot, saved, *, recent_author_ids=()):
        preferences = self._effective_preferences(db, snapshot)
        authors = db.get_discovery_author_preferences()
        options = dict(get_setting=db.get_setting, normalize=normalize_tag,
                       total_works=self._population_size(saved), recent_author_ids=recent_author_ids)
        observer = self.shadow_observer
        if observer is None:
            return discovery_ranking.rank_candidates(candidates, preferences, authors, **options)
        ordered, frames, scores = discovery_ranking.rank_candidates_with_diagnostics(
            candidates, preferences, authors, **options)
        if ordered:
            def rows():
                labels = shadow_judgments(db, tuple(c['work_id'] for c in ordered))
                result = []
                for rank, candidate in enumerate(ordered, 1):
                    wid = candidate['work_id']
                    result.append(dict(work_id=wid, author_id=candidate.get('author_id'), base_rank=rank,
                                       frame=frames[wid], base_score=scores[wid]['score'],
                                       score_breakdown=scores[wid], **labels[wid]))
                return result
            notify_shadow(lambda: observer.ranking_finalized(rows), route='ranking')
        return ordered, frames

    def shadow_image(self, work_id, page, image):
        observer = self.shadow_observer
        if observer is not None:
            notify_shadow(lambda: observer.submit_image(work_id, page, image), route='image')

    def prefetch_shadow_observer(self):
        observer = self.shadow_observer
        if observer is None:
            return None

        def captured(work_id, page, image):
            if self.shadow_observer is observer:
                observer.submit_image(work_id, page, image)

        return captured

    def prefetch_thumbnail_observer(self):
        observer = self.shadow_observer
        if observer is None or not observer.can_analyze_prefetch_thumbnail():
            return None

        def current():
            return (self.shadow_observer is observer
                    and observer.can_analyze_prefetch_thumbnail())

        return current, observer.submit_prefetch_thumbnail

    def shadow_exposure(self, session_id, token, artworks, index, frames, pin):
        observer = self.shadow_observer
        if (observer is None or not 0 <= index < len(artworks)
                or artworks[index].work_id != token.work_id):
            return
        image = notify_shadow(peek_learning_image, pin, token.work_id, token.page_no, route='exposure_image')
        variant = image.variant if image is not None else None
        # The accepted view queue can be a merge of several ranking results.
        # Capture the pending set and frame map at the actual exposure boundary.
        candidates = tuple((item.work_id, frames.get(item.work_id)) for item in artworks[index:])

        def record():
            def row():
                wid = token.work_id
                return dict(session=session_id, work_id=wid, page=token.page_no, base_rank=1,
                            session_position=index + 1,
                            frame=candidates[0][1], pending_candidates=candidates,
                            **shadow_judgments(self._database(), (wid,))[wid])
            notify_shadow(lambda: observer.candidate_exposed(row, variant), route='exposure')

        notify_shadow(self._submit, record, route='exposure_queue')
        if image is not None:
            self.shadow_image(token.work_id, token.page_no, image)

    def close(self):
        if self.local_tag_view is not None:
            self.local_tag_view.close()
        super().close()

    @staticmethod
    def _record_for(candidate):
        wid = positive_id(candidate.get('work_id'))
        aid = positive_id(candidate.get('author_id'))
        if not wid or not aid: raise ValueError('invalid discovery identity')
        tags = candidate.get('tags') or []
        if not isinstance(tags, (list, tuple)) or any(not isinstance(x, str) for x in tags):
            raise ValueError('invalid discovery tags')
        thumb = thumbnail_url(candidate.get('thumbnail_url'))
        if not thumb: raise ValueError('discovery thumbnail unavailable')
        DiscoveryLearningService._description_for(candidate)
        return RemoteBookmark(wid, 'illustration', 'show', str(candidate.get('title') or ''), aid,
                              str(candidate.get('author_name') or ''), tuple(tags), thumb, '', 1, None,
                              candidate.get('x_restrict') if candidate.get('x_restrict') in (0, 1, 2) else None,
                              page_count_known=False)

    @staticmethod
    def _description_for(candidate):
        """Only already-present GET fields: None means never acquired."""
        value = candidate.get('description')
        if value is None:
            return None
        if type(value) is not str or len(value) > 131072:
            raise ValueError('invalid discovery description')
        return value

    @classmethod
    def _artwork_for(cls,candidate):
        work=cls._record_for(candidate).as_artwork()
        description=cls._description_for(candidate)
        return replace(work, description=description) if description is not None else work

    def _accept_metadata(self, candidate, *, copy=True, rebuild_artworks=True, record=None):
        if record is None:
            record = self._record_for(candidate)
        artwork = record.as_artwork()
        description = self._description_for(candidate)
        if description is not None:
            artwork = replace(artwork, description=description)
        self._candidates[record.work_id] = deepcopy(candidate) if copy else candidate
        self._candidate_media[record.work_id] = (record, artwork)
        self._metadata[record.work_id] = {'tags':record.tags,'author_id':record.author_id,
                'author_name':record.author_name,'source':candidate['source'], 'thumbnail_url':record.thumbnail}
        if rebuild_artworks:
            self.artworks = tuple(artwork for _, artwork in self._candidate_media.values())
        for session in self._sessions.values():
            session.repository.artwork_metadata[record.work_id] = deepcopy(self._metadata[record.work_id])

    async def initialize_once(self, refresh_context_callback=None, *, is_current=None):
        """Configured app startup and first tab share original initial_load.

        Construction performs no GET. The app explicitly invokes this lifecycle
        entry once configured; views attach to it. A cancelled waiter cannot
        cancel app-owned work. No claims remaining stops before the next phase.
        Empty/failure is an initial result; the original active-view restock
        policy, or explicit retry, owns recovery instead of repeating startup.
        """
        import asyncio
        claim = is_current if is_current is not None else lambda: True
        for _ in range(2):
            if self._close_future is not None:
                raise RuntimeError('learning service is closed')
            if self._initial_task is None or (self._initial_task.done() and not self._initial_finished):
                self._initial_claims = [claim]
                self._initial_task = asyncio.create_task(self._initialize_worker(refresh_context_callback))
                self._initial_task.add_done_callback(self._initial_settled)
            elif not self._initial_task.done():
                self._initial_claims.append(claim)
            result = await asyncio.shield(self._initial_task)
            # A predecessor can have decided to stop before this view joined.
            if result is not None or self._close_future is not None or not claim():
                return result
        return None

    def _initial_current(self):
        return self._close_future is None and any(claim() for claim in tuple(self._initial_claims))

    def _initial_settled(self,task):
        if task is self._initial_task:self._initial_claims=[]
        if not task.cancelled():task.exception()  # Observe eventual failure after a cancelled UI waiter.

    async def _initialize_worker(self,refresh_context_callback):
        from .request_policy import read_operation_owner, ReadOperationCancelled
        self.initial_load_status='running'
        try:
            if not self._initial_current():
                self.initial_load_status='stopped';return None
            # Original discovery_tab computes its initial preference/trend cache
            # before scheduling initial source acquisition (fixed L4786-4788).
            await self.trend_snapshot()
            if not self._initial_current():
                self.initial_load_status='stopped';return None
            if refresh_context_callback is not None:
                # The initial worker is shared with a separately authorized
                # application startup; detach only when no live claim remains.
                with read_operation_owner(self._initial_current):
                    await refresh_context_callback()
            if not self._initial_current():
                self.initial_load_status='stopped';return None
            result=await self.fetch_candidates(is_current=self._initial_current)
            if result is None:
                self.initial_load_status='stopped';return None
            self._initial_finished=True
            self.initial_load_status='failed' if result.nothing_and_failed else 'complete'
            return result
        except ReadOperationCancelled:
            self.initial_load_status='stopped'
            return None
        except Exception:
            self._initial_finished=True
            self.initial_load_status='failed'
            raise

    async def fetch_candidates(self, *, exclude_ids=(), recent_author_ids=(), is_current=None):
        # Multiple active views share one accepted source acquisition. Cancelling
        # a waiter cannot cancel the FIFO worker or start another concurrent GET.
        claim = is_current if is_current is not None else lambda: True
        for _ in range(2):
            with self._lifecycle_lock:
                if self._close_future is not None:
                    raise RuntimeError('learning service is closed')
                future = self._candidate_fetch_future
                if future is None or future.done():
                    self._candidate_fetch_claims = [claim]
                    future = self._candidate_fetch_future = self._executor.submit(
                        self._fetch_claimed, tuple(exclude_ids))
                else:
                    self._candidate_fetch_claims.append(claim)
            future.add_done_callback(self._release_fetch_claims)
            batch = await self._wait(future)
            # None signifies that no live claim reached identity or source admission.
            if batch is not None or self._close_future is not None or not claim():
                break
        if batch is None or not batch.artworks:
            return batch
        order, frames = await self.rank_pending(tuple(a.work_id for a in batch.artworks), recent_author_ids)
        artworks = {a.work_id: a for a in batch.artworks}
        records = {r.work_id: r for r in batch.records}
        return replace(batch, artworks=tuple(artworks[wid] for wid in order),
                       records=tuple(records[wid] for wid in order), frames=frames)

    def _release_fetch_claims(self,future):
        with self._lifecycle_lock:
            if self._candidate_fetch_future is future:
                self._candidate_fetch_claims=[]

    def _fetch_claimed(self,exclude_ids):
        if not self._fetch_has_claim():return None
        return self._fetch_candidates(exclude_ids,is_current=self._fetch_has_claim)

    def _fetch_has_claim(self):
        with self._lifecycle_lock:
            if self._close_future is not None:
                return False
            claims = tuple(self._candidate_fetch_claims)
        return any(claim() for claim in claims)

    async def refill_snapshot(self):
        """Local, fresh candidate/history snapshot; never opens a new UI session."""
        snapshot = self.local_tag_view.snapshot() if self.local_tag_view else None
        def read():
            db=self._database()
            saved=self.saved_ids() if callable(self.saved_ids) else self.saved_ids
            excluded=set(str(x) for x in saved)|self._seed_saved|set(db.get_judged_work_ids())|set(db.get_hidden_work_ids())
            hidden=set(db.get_hidden_author_ids())
            ordered,frames=self._rank(db,
                [c for wid,c in self._candidates.items() if wid not in excluded and c.get('author_id') not in hidden],
                snapshot, saved)
            records=tuple(self._candidate_media[c['work_id']][0] for c in ordered)
            all_records=tuple(record for record, _ in self._candidate_media.values())
            return DiscoveryBatch(tuple(self._candidate_media[c['work_id']][1] for c in ordered),records,frames,(),(),
                {c['work_id']:self._description_for(c) for c in ordered}),all_records
        return await self._wait(self._submit(read))

    def _fetch_candidates(self, exclude_ids, *, is_current=None):
        db = self._database()
        if is_current is not None and not is_current():
            return None
        reader = _Reader(self.reader, is_current)
        try:
            reader.require_identity()
        except discovery_engine.DiscoveryAcquisitionStopped:
            if reader.acquisition_stop is not None:
                raise reader.acquisition_stop from None
            return None
        following = self.following() if callable(self.following) else self.following
        saved = self.saved_ids() if callable(self.saved_ids) else self.saved_ids
        saved = frozenset(str(x) for x in saved) | self._seed_saved
        # Only an unknown source uses the imported legacy rows. An explicitly
        # acquired empty snapshot is authoritative and stays empty.
        following = (tuple(db.get_following_users(sort_by="follow_order", sort_order="asc"))
                     if following is None else tuple(following))
        facade = _SourceDatabase(db, following, saved | self._seed_known, db.get_discovery_preferences)
        judged = db.get_judged_work_ids()
        hidden_authors = set(db.get_hidden_author_ids())
        excluded = set(exclude_ids) | saved | self._seed_known | set(judged) | set(db.get_hidden_work_ids())
        pending = [c for wid,c in self._candidates.items() if wid not in excluded and c.get('author_id') not in hidden_authors]
        result = discovery_engine.get_next_batch(n=30, sources=SOURCES,
                    exclude_ids=excluded | {c['work_id'] for c in pending}, db=facade, client=reader)
        if reader.acquisition_stop is not None:
            raise reader.acquisition_stop from None
        valid, rejected = [], False
        for candidate in result.items:
            if candidate.get('author_id') in hidden_authors: continue
            try: record = self._record_for(candidate)
            except (ValueError, TypeError): rejected = True; continue
            valid.append((candidate, record))
        # Persist metadata before a UI can accept a judgment. Never create a works
        # row: acquiring/queuing an image is not proof of a managed saved receipt.
        with db._transaction() as conn:
            for candidate, _ in valid:
                conn.execute('INSERT INTO managed_discovery_candidate VALUES (?,?) ON CONFLICT(work_id) DO NOTHING',
                    (candidate['work_id'], json.dumps(candidate,ensure_ascii=False,sort_keys=True)))
        accepted_any = False
        for candidate, record in valid:
            if candidate['work_id'] not in self._candidates:
                self._accept_metadata(candidate, rebuild_artworks=False, record=record)
                accepted_any = True
        if accepted_any:
            self.artworks = tuple(artwork for _, artwork in self._candidate_media.values())
        if getattr(result, 'cancelled', False):
            return None
        unique = {c['work_id']:c for c in pending + [item for item, _ in valid]}.values()
        records = tuple(self._candidate_media[c['work_id']][0] for c in unique)
        return DiscoveryBatch(tuple(self._candidate_media[c['work_id']][1] for c in unique), records, {},
                     tuple(result.ok), tuple(result.failed) + (('invalid_metadata',) if rejected else ()),
                     {c['work_id']:self._description_for(c) for c in unique})

    async def description_snapshot(self):
        """Re-read cached candidate text only; never asks the network reader."""
        return await self._wait(self._submit(self._candidate_descriptions))

    def _candidate_descriptions(self):
        self._database()
        return {wid: self._description_for(candidate) for wid, candidate in self._candidates.items()}

    async def restore_display_snapshot(self):
        """Read the three local display inputs on the same storage worker turn."""
        snapshot = self.local_tag_view.snapshot() if self.local_tag_view else None

        def read():
            descriptions = self._candidate_descriptions()
            records = tuple(record for record, _ in self._candidate_media.values())
            return descriptions, records, self._trend_snapshot(snapshot)

        return await self._wait(self._submit(read))

    def candidate_records(self):
        return self._submit(lambda: tuple(self._record_for(c) for c in self._candidates.values())).result()

    async def trend_snapshot(self):
        snapshot = self.local_tag_view.snapshot() if self.local_tag_view else None
        return await self._wait(self._submit(self._trend_snapshot, snapshot))

    def _trend_snapshot(self, snapshot=None):
        db = self._database()
        count = len(db.get_judged_work_ids())
        saved = self.saved_ids() if callable(self.saved_ids) else self.saved_ids
        rows = discovery_ranking.trend_rows(self._effective_preferences(db, snapshot),total_works=self._population_size(saved),
                  get_setting=db.get_setting) if count >= TREND_MIN_JUDGMENTS else []
        merged = self.local_tag_view.merge_preferences({}, snapshot) if self.local_tag_view and snapshot else {}
        local_rows = tuple({'tag':tag, 'display':value['display_tag'], 'count':value['seed_saved']} for tag,value in sorted(merged.items(), key=lambda pair:(-pair[1]['seed_saved'], pair[0])))
        revision = (snapshot.epoch, snapshot.fingerprint) if snapshot and local_rows else None
        return {'judged':count,'rows':tuple(rows),'ready':count >= TREND_MIN_JUDGMENTS, 'local_seed_rows':local_rows, 'local_revision':revision}

    def ranking_preferred_tag_sets(self):
        """Read the base and effective ranking tags from the same DB snapshot."""
        from .ranking_preferred_tags import preferred_tag_set

        local = self.local_tag_view
        snapshot = local.snapshot() if local is not None else None

        def read():
            base = self._database().get_discovery_preferences()
            base_tags = preferred_tag_set(base)
            if snapshot is None:
                return base_tags, base_tags
            return base_tags, preferred_tag_set(local.merge_preferences(base, snapshot))

        return self._submit(read).result()

    def base_preferred_tags(self):
        from .ranking_preferred_tags import preferred_tag_set
        return self._submit(lambda: preferred_tag_set(self._database().get_discovery_preferences())).result()

    def preferred_tags(self):
        """世間ランキングの好みタグ印用（元 ranking_tab.py:519-530）。worker の外から呼ぶ同期 API。"""
        from .ranking_preferred_tags import preferred_tag_set
        snapshot = self.local_tag_view.snapshot() if self.local_tag_view else None
        return self._submit(lambda: preferred_tag_set(self._effective_preferences(self._database(), snapshot))).result()

    def trend_rows_base(self):
        return self._submit(self._trend_snapshot, None).result()['rows']

    def trend_rows(self):
        """Synchronous recommendation worker API, never call from this worker."""
        snapshot = self.local_tag_view.snapshot() if self.local_tag_view else None
        return self._submit(self._trend_snapshot, snapshot).result()['rows']

    async def open_session(self):
        from .crash_evidence import record_startup_phase
        record_startup_phase('learning_restore_begin')
        try:
            if self.local_tag_view is not None:
                self.refresh_saved_seeds()
            snapshot = self.local_tag_view.snapshot() if self.local_tag_view else None
            result = await self._wait(self._submit(self._open_session, snapshot))
        except BaseException:
            record_startup_phase('learning_restore_interrupted')
            raise
        record_startup_phase('learning_restore_end')
        return result

    def _open_session(self, local_snapshot=None):
        snapshot = super()._open_session()
        db = self._database()
        saved = self.saved_ids() if callable(self.saved_ids) else self.saved_ids
        saved = frozenset(str(x) for x in saved) | self._seed_saved
        hidden_authors = set(db.get_hidden_author_ids())
        hidden_works = set(db.get_hidden_work_ids())
        ordered, self.frames = self._rank(db,
            [c for wid,c in self._candidates.items() if wid not in snapshot.judged_ids and wid not in saved and wid not in hidden_works and c.get('author_id') not in hidden_authors],
            local_snapshot, saved)
        remainder = [c for c in self._candidates.values() if c['work_id'] in snapshot.judged_ids]
        self.artworks = tuple(self._candidate_media[c['work_id']][1] for c in ordered + remainder)
        return snapshot

    def _review_snapshot(self, session_id):
        result = self._session(session_id).repository.review_snapshot()
        saved = self.saved_ids() if callable(self.saved_ids) else self.saved_ids
        saved = frozenset(str(x) for x in saved) | self._seed_saved
        for row in result['rows']:
            candidate = self._candidates.get(row['work_id']) or self._legacy_history.get(row['work_id'])
            if candidate is None: raise ValueError('unknown discovery history identity')
            row['title'] = candidate.get('title') or row['work_id']
            # Projection from the caller's verified managed-receipt inventory;
            # never mutate a legacy works row or treat queue acceptance as saved.
            row['work_meta'] = ({'legacy_saved_snapshot':True} if row['work_id'] in self._seed_saved else {'verified_managed_receipt':True}) if row['work_id'] in saved else None
            row['is_deleted'] = False
        return result

    def recommendation_snapshot(self):
        def read():
            db = self._database()
            with db.lock:
                rows = db.conn.execute('SELECT work_id,verdict,recommend_dismissed FROM discovery_swipe_history ORDER BY judged_at DESC, work_id').fetchall()
            return {'works':tuple(deepcopy(c) for c in (self._legacy_history | self._candidates).values()),
                    'search_mode':(db.get_setting('discovery_search_mode','all') or 'all'),
                    'hated_ids':frozenset(r['work_id'] for r in rows if r['verdict']=='hate'),
                    'author_seed_bookmarked':{aid:counts['seed_bookmarked'] for aid,counts in db.get_discovery_author_preferences().items()},
                    'judged_ids':frozenset(r['work_id'] for r in rows),
                    'superlike_ids':frozenset(r['work_id'] for r in rows if r['verdict']=='superLike' and not r['recommend_dismissed']),
                    'superlike_order':tuple(r['work_id'] for r in rows if r['verdict']=='superLike' and not r['recommend_dismissed'])}
        return self._submit(read).result()

    async def rank_pending(self, work_ids, recent_author_ids=()):
        snapshot = self.local_tag_view.snapshot() if self.local_tag_view else None
        def rank():
            db=self._database()
            saved=self.saved_ids() if callable(self.saved_ids) else self.saved_ids
            ordered,frames=self._rank(db, [self._candidates[wid] for wid in work_ids], snapshot, saved,
                                      recent_author_ids=tuple(recent_author_ids))
            return tuple(c['work_id'] for c in ordered),frames
        return await self._wait(self._submit(rank))

    def _population_size(self, saved):
        return self._seed_population_size + len(set(str(x) for x in saved) - self._seed_known)

    async def resolve_history_candidate(self, work_id, *, is_current=None):
        def current():
            return is_current is None or is_current()

        def resolve():
            if not current():
                return
            db=self._database()
            if work_id in self._candidates:return
            if work_id not in self._legacy_history:raise ValueError('unknown history work')
            reader = _Reader(self.reader, current)
            try:
                raw = reader.get_discovery_work(work_id)
            except discovery_engine.DiscoveryAcquisitionStopped:
                if reader.acquisition_stop is not None:
                    raise reader.acquisition_stop from None
                return
            if not current():
                return
            if str(raw.get('id'))!=work_id:raise ValueError('history metadata identity mismatch')
            candidate={'work_id':work_id,'title':raw.get('title'),'author_id':raw.get('user_id'),
                'author_name':raw.get('user_name'),'thumbnail_url':raw.get('thumbnail_url'),
                'tags':raw.get('tags'),'source':self._legacy_history[work_id]['source']}
            # This detail GET already occurs for the explicit history
            # resolution. Preserve its description here instead of issuing a
            # second request from the summary button.
            if raw.get('description') is not None:
                candidate['description']=self._description_for(raw)
            record = self._record_for(candidate)
            with db._transaction() as conn:
                if not current():
                    return
                conn.execute('INSERT INTO managed_discovery_candidate VALUES (?,?) ON CONFLICT(work_id) DO NOTHING',
                    (work_id,json.dumps(candidate,ensure_ascii=False,sort_keys=True)))
            self._accept_metadata(candidate)
            if raw.get('first_view_url'):
                # This response belongs to the immediate open. Keep the legacy
                # candidate payload independent of a reader's display URL.
                return replace(record, page_count=raw['page_count'], page_count_known=True,
                               illustration_type=raw['illust_type'], first_view_url=raw['first_view_url'])
        return await self._wait(self._submit(resolve))

    async def settings_snapshot(self):
        from .discovery_settings import read_settings
        return await self._wait(self._submit(lambda:read_settings(self._database())))

    def submit_settings_update(self,expected_revision,values,operation_id):
        from .discovery_settings import update_settings
        accepted=deepcopy(dict(values))
        return self._submit(lambda:update_settings(self._database(),expected_revision,accepted,operation_id))

    def search_mode(self):
        def read():
            value=self._database().get_setting('discovery_search_mode','all') or 'all'
            return value if value in ('all','safe','r18') else 'all'
        return self._submit(read).result()
