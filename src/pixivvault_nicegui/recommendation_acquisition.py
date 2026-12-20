"""Explicit recommendation acquisition over injected read-only Pixiv methods.

Original recommend_tab.py: top five trend searches, independent added-tag paging,
judged/hidden filtering, boost registry, nonempty carryover and retry same page.
Only the dedicated recommendation preference sidecar is written.
"""
from __future__ import annotations
from dataclasses import asdict, replace
import json
from threading import RLock
from .recommendation_state import (RecommendationCancelled, RecommendationError, RecommendationGroup,
    RecommendationWork, identifier, text, MAX_RECORDS)
from .acquisition_stop import stop_code
from .request_policy import request_checkpoint, request_scope


def work(row):
    return RecommendationWork.from_record(row)


def encode(group):
    return asdict(group)


def decode(row):
    if type(row) is not dict or len(row['works']) > MAX_RECORDS:
        raise RecommendationError()
    return RecommendationGroup(text(row['key']),text(row['title']),
        tuple(RecommendationWork(**r) for r in row['works']),
        int(row.get('page',1)),int(row.get('total',0)),bool(row.get('exhausted',False)))


class PixivRecommendationAdapter:
    """No model calls, no cookie ownership; the application owns the reader."""
    def __init__(self,reader):
        self.reader=reader
    def search(self,tag,page,mode):
        return self._read(self.reader.search_recommendation_illusts, tag, page=page, mode=mode, lane='interactive')
    def author(self,author_id,limit,excluded_ids):
        count=0
        def stop(row):
            nonlocal count
            if str(row.get('id','')) not in excluded_ids:
                count+=1
            return count > limit
        rows=self._read(self.reader.get_user_works, author_id, early_exit_checker=stop, lane='interactive')
        return [r for r in rows if str(r.get('id','')) not in excluded_ids][:limit]
    def detail(self,work_id):
        return self._read(self.reader.get_recommendation_work, work_id)

    @staticmethod
    def _read(method, *args, **kwargs):
        with request_scope(wait_for_local_read_gate=True):
            request_checkpoint()
            value = method(*args, **kwargs)
            request_checkpoint()
            return value


class RecommendationAcquisition:
    def __init__(self,controller,source=None,trend_provider=None,judged_provider=None):
        self.controller=controller
        self.source=source
        self.trend_provider=trend_provider
        self.judged_provider=judged_provider
        self.errors={}
        self._mutex=RLock()
        self.visible_limit=12  # Two large-card rows, the original default.

    def _raise_refusal(self, error):
        code = stop_code(error)
        if code is not None:
            if code != 'network_gate_busy':
                self.errors = {key: value for key, value in self.errors.items()
                               if value not in ('fetch_failed', 'fetch_failed_retry_same_page')}
            raise error
        if isinstance(error, RecommendationCancelled):
            raise error
        request_checkpoint()

    def _rows_limit(self, visible_limit):
        if visible_limit is None:
            return self.visible_limit
        if type(visible_limit) is not int or visible_limit not in (12, 16, 24):
            raise RecommendationError()
        return visible_limit

    def envelope(self,source,settings):
        raw=settings.get('recommend_acquisition_state')
        if raw is None:
            return dict(cache={},boosts={},added=[dict(tag=t,display=d) for t,d in source.added_tags])
        result=json.loads(raw)
        if type(result) is not dict or set(result)!={'cache','boosts','added'}:
            raise RecommendationError()
        if not set(result['cache']) <= {'certain','boosted','superlike','trend_added'}:
            raise RecommendationError()
        return result

    def decorate(self,state,source,settings):
        env=self.envelope(source,settings)
        sections=dict(state['sections'])
        unavailable=set(state['unavailable'])
        hidden=set(state['hidden_works']);authors=set(state['hidden_authors'])
        registry=dict(source.boosted)
        for aid,entry in env['boosts'].items():
            identifier(aid)
            if entry['enabled']:registry[aid]=text(entry['name'])
            else:registry.pop(aid,None)
        for kind,rows in env['cache'].items():
            sections[kind]=tuple(decode(row) for row in rows)
            unavailable.discard(kind)
        # A cached detail is not a judgment: current verdict order owns membership.
        current_super=dict(source.sections).get('superlike')
        if current_super is not None:
            cached={w.work_id:w for g in sections.get('superlike',()) for w in g.works}
            sections['superlike']=tuple(RecommendationGroup(g.key,g.title,
                tuple(cached.get(w.work_id,w) for w in g.works
                      if not cached.get(w.work_id,w).unavailable)) for g in current_super)
        added_tags={row['tag'] for row in env['added']}
        if 'trend_added' in sections:
            sections['trend_added']=tuple(g for g in sections['trend_added'] if g.key in added_tags)
        if 'boosted' in sections:
            # Preserve old carryover without a registry table; apply explicit removals.
            sections['boosted']=tuple(g for g in sections['boosted']
                if g.key not in env['boosts'] or env['boosts'][g.key]['enabled'])
        work_titles = {key: name for key, name in source.hidden_work_titles if key in hidden and name}
        author_names = {key: name for key, name in source.hidden_author_names if key in authors and name}
        for kind,groups in sections.items():
            for group in groups:
                for work in group.works:
                    if work.work_id in hidden and work.title:
                        work_titles.setdefault(work.work_id, work.title)
                    if work.author_id in authors and work.author_name:
                        author_names.setdefault(work.author_id, work.author_name)
            sections[kind]=tuple(RecommendationGroup(g.key,g.title,
                tuple(w for w in g.works if w.work_id not in hidden and w.author_id not in authors),
                g.page,g.total,g.exhausted) for g in groups)
        trends=()
        if self.trend_provider is not None:
            try:
                trends=tuple(dict(row) for row in self.trend_provider())
                for row in trends:
                    text(row['tag']);text(row.get('display') or row['tag'])
                unavailable.discard('trend')
                self.errors.pop('trend',None)
            except Exception:
                trends=()
                unavailable.add('trend')
                self.errors['trend']='trend_unavailable'
        if not env['added']:
            sections.setdefault('trend_added',())
            # The original list is known empty, even when no searches were made.
            unavailable.discard('trend_added')
        acquisition_connected = self.source is not None
        state.update(sections=sections,unavailable=tuple(sorted(unavailable)),
            hidden_work_titles=work_titles,hidden_author_names=author_names,
            trends=trends,added_tags=tuple(env['added']),boosted=tuple(registry.items()),
            errors=dict(self.errors),acquisition_connected=acquisition_connected,
            can_acquire=acquisition_connected and state['writable'])
        return state

    def begin(self,revision,*,require_source=True):
        c=self.controller
        if c.preferences is None or (require_source and self.source is None):
            raise RecommendationError()
        state=c.snapshot()
        if revision!=state['revision']:raise RecommendationError()
        _,_,settings=c.preferences.snapshot()
        env=self.envelope(c._snapshot,settings)
        return state,env

    def excluded(self,state):
        judged=set(self.controller._snapshot.judged)
        if self.judged_provider is not None:
            judged.update(identifier(str(v)) for v in self.judged_provider())
        return judged|set(state['hidden_works'])

    def filtered(self,rows,state,existing=()):
        excluded=self.excluded(state)|set(existing)
        hidden_authors=set(state['hidden_authors']);result=[]
        for raw in rows:
            value=work(raw)
            if value.work_id in excluded or value.author_id in hidden_authors:continue
            excluded.add(value.work_id);result.append(value)
            if len(result)>MAX_RECORDS:raise RecommendationError()
        return tuple(result)

    def search(self,tag,display,page,state,existing=()):
        result=self.source.search(tag,page,self.controller._snapshot.search_mode)
        values=self.filtered(result['works'],state,existing)
        total=result.get('total') or len(values)
        if type(total) is not int or total<0:raise RecommendationError()
        return RecommendationGroup(tag,display,values,page,total,
            not values or len(values)+len(existing)>=total)

    def store(self,env,revision):
        # Never commit a cache that the normal reader will reject.
        for rows in env['cache'].values():
            for row in rows:decode(row)
        request_checkpoint()
        self.controller.preferences.store_acquisition(env,revision)
        return self.controller.snapshot()

    def update(self,revision,*,visible_limit=None):
        limit = self._rows_limit(visible_limit)
        with self._mutex:
            self.controller.refresh()
            state,env=self.begin(revision)
            errors={}
            # Each shelf may fail independently; successful shelves publish together
            # with CAS. Empty/failing searches do not erase previous good carryover.
            for kind,tags in (('certain',state['trends'][:5]),('trend_added',env['added'])):
                picked=[]
                prior={g.key:g for g in state['sections'].get(kind,())}
                for row in tags:
                    tag=text(row['tag']);display=text(row.get('display') or tag)
                    try:
                        group=self.search(tag,display,1,state)
                        if group.works:picked.append(encode(group))
                    except Exception as error:
                        self._raise_refusal(error)
                        errors[kind+':'+tag]='fetch_failed'
                        if tag in prior:picked.append(encode(prior[tag]))
                if picked:env['cache'][kind]=picked
            boosted=[]
            prior_boosted={g.key:g for g in state['sections'].get('boosted',())}
            excluded=self.excluded(state)
            for aid,name in state['boosted']:
                if aid in state['hidden_authors']:continue
                try:
                    rows=self.source.author(aid,limit,excluded)
                    values=self.filtered(rows,state)[:limit]
                    if values:boosted.append(encode(RecommendationGroup(aid,name,values)))
                except Exception as error:
                    self._raise_refusal(error)
                    errors['boosted:'+aid]='fetch_failed'
                    if aid in prior_boosted:boosted.append(encode(prior_boosted[aid]))
            if boosted:env['cache']['boosted']=boosted
            previous=dict(self.controller._snapshot.sections).get('superlike',())
            if previous:
                values=[]
                shown=0
                cached={w.work_id:w for row in env['cache'].get('superlike',()) for w in decode(row).works}
                for old in previous[0].works:
                    prior=cached.get(old.work_id,old)
                    if old.work_id in state['hidden_works'] or prior.author_id in state['hidden_authors']:
                        values.append(prior)
                        continue
                    if shown>=limit*3:
                        values.append(replace(prior,unavailable=True))
                        continue
                    try:
                        row=self.source.detail(old.work_id)
                        if not row:
                            fresh=replace(prior,deleted=bool(prior.thumbnail_url),unavailable=not bool(prior.thumbnail_url))
                        else:
                            fresh=work(row)
                            if fresh.work_id!=old.work_id:raise RecommendationError()
                            if not fresh.thumbnail_url:fresh=replace(prior,unavailable=True)
                    except Exception as error:
                        self._raise_refusal(error)
                        errors['superlike:'+old.work_id]='fetch_failed'
                        fresh=replace(prior,deleted=False,unavailable=not bool(prior.thumbnail_url))
                    values.append(fresh)
                    if not fresh.unavailable and fresh.author_id not in state['hidden_authors']:shown+=1
                chunks=[values[i:i+MAX_RECORDS] for i in range(0,len(values),MAX_RECORDS)] or [[]]
                env['cache']['superlike']=[encode(RecommendationGroup('superlike',previous[0].title,tuple(chunk))) for chunk in chunks]
            previous_errors = self.errors
            self.errors = errors
            try:
                return self.store(env,revision)
            except Exception:
                self.errors = previous_errors
                raise

    def add_trend(self,tag,display,revision):
        tag=text(tag);display=text(display)
        if not tag:raise RecommendationError()
        with self._mutex:
            state,env=self.begin(revision)
            if any(r['tag']==tag for r in env['added']):return state
            # Failure commits neither registration nor page; retry is the same GET.
            try:
                group=self.search(tag,display or tag,1,state)
            except Exception as error:
                self._raise_refusal(error)
                raise
            if not group.works:return state
            env['added'].append(dict(tag=tag,display=display or tag))
            env['cache'].setdefault('trend_added',[]).append(encode(group))
            return self.store(env,revision)

    def remove_trend(self,tag,revision):
        with self._mutex:
            state,env=self.begin(revision,require_source=False)
            env['added']=[r for r in env['added'] if r['tag']!=tag]
            env['cache']['trend_added']=[r for r in env['cache'].get('trend_added',[]) if r['key']!=tag]
            return self.store(env,revision)

    def next_page(self,kind,tag,revision):
        if kind not in ('certain','trend_added'):raise RecommendationError()
        with self._mutex:
            state,env=self.begin(revision)
            raw_groups=(tuple(decode(r) for r in env['cache'][kind]) if kind in env['cache'] else dict(self.controller._snapshot.sections).get(kind,()))
            old=next((g for g in raw_groups if g.key==tag),None)
            if old is None or old.exhausted:return state
            try:
                group=self.search(tag,old.title,old.page+1,state,tuple(w.work_id for w in old.works))
            except Exception as error:
                self._raise_refusal(error)
                self.errors[kind+':'+tag]='fetch_failed_retry_same_page'
                raise
            combined=RecommendationGroup(tag,old.title,old.works+group.works,
                group.page,group.total,group.exhausted)
            rows=env['cache'].get(kind,[encode(g) for g in raw_groups])
            env['cache'][kind]=[encode(combined) if r['key']==tag else r for r in rows]
            self.errors.pop(kind+':'+tag,None)
            return self.store(env,revision)

    def boost(self,author_id,name,enabled,revision,*,visible_limit=None,fetch_works=True):
        limit = self._rows_limit(visible_limit)
        identifier(author_id);text(name)
        if type(enabled) is not bool:raise RecommendationError()
        with self._mutex:
            # Registration needs no GET and remains available in offline mode.
            c=self.controller
            if c.preferences is None:raise RecommendationError()
            state=c.snapshot()
            if state['revision']!=revision:raise RecommendationError()
            _,_,settings=c.preferences.snapshot()
            env=self.envelope(c._snapshot,settings)
            env['boosts'][author_id]=dict(name=name,enabled=enabled)
            self.store(env,revision)
            if enabled and fetch_works and self.source is not None:
                state=c.snapshot();revision=state['revision']
                try:
                    values=self.filtered(self.source.author(author_id,limit,self.excluded(state)),state)
                except Exception as error:
                    self._raise_refusal(error)
                    self.errors['boosted:'+author_id]='fetch_failed'
                else:
                    if values:
                        rows=env['cache'].get('boosted',[encode(g) for g in state['sections'].get('boosted',())])
                        env['cache']['boosted']=[r for r in rows if r['key']!=author_id]+[encode(RecommendationGroup(author_id,name,values))]
                        return self.store(env,revision)
            return c.snapshot()

    def more_author(self,author_id,limit,revision,*,visible_limit=None):
        identifier(author_id)
        initial = self._rows_limit(visible_limit)
        if type(limit) is not int or limit not in (initial * 2, initial * 3):
            raise RecommendationError()
        with self._mutex:
            state,env=self.begin(revision)
            name=dict(state['boosted']).get(author_id)
            if name is None or author_id in state['hidden_authors']:return state
            try:
                values=self.filtered(self.source.author(author_id,limit,self.excluded(state)),state)[:limit]
            except Exception as error:
                self._raise_refusal(error)
                raise
            if values:
                rows=env['cache'].get('boosted',[encode(g) for g in state['sections'].get('boosted',())])
                env['cache']['boosted']=[r for r in rows if r['key']!=author_id]+[encode(RecommendationGroup(author_id,name,values))]
                return self.store(env,revision)
            return state
