"""Original public ranking/tag-search contracts, with an injected GET-only reader.

No HTTP client, cookies, DB, model, or renderer is constructed here. The optional premium vault is a separate original operation; no main Cookie
identity is borrowed by its tag-search branch.
"""
from dataclasses import dataclass,field,replace
from datetime import datetime
import time
from .pixiv_read_client import HTTPStatusRejected, MAX_OPERATION_SECONDS, read_deadline_scope
from .managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkStopped
from .request_policy import request_scope
from .bookmark_remote_adapter import RemoteBookmark, borrowed_work_unavailable, positive_id, thumbnail_url
from .premium_read import (BorrowedReadUnavailable, VaultError, borrow_enabled, borrowed_search_order_label,
    borrow_failure, own_read_scope, own_search_note, require_borrow_ready)

MODES={'daily':'日間','weekly':'週間','monthly':'月間','rookie':'新人'}
CONTENTS={'illust':'イラスト','manga':'マンガ','ugoira':'うごイラ','novel':'小説'}
SORTS={'rank':'公式順','rating_count':'評価数','view_count':'閲覧数','momentum':'伸びしろ'}

class RankingUnavailable(ValueError):
    def __init__(self, message='このモードは利用できません。', *, code=None): self.code=code; super().__init__(message)
class RankingReadFailed(ValueError):
    def __init__(self,code=None,*,display_refusal=None):
        self.code=code; self.display_refusal=display_refusal
        super().__init__('ranking read failed')

@dataclass(frozen=True)
class RankingQuery:
    mode: str='daily'
    content: str='illust'
    date: str|None=None
    r18: bool=False
    exclude_ai: bool=False
    tag: str=''
    def __post_init__(self):
        if self.mode not in MODES or self.content not in CONTENTS or type(self.r18) is not bool or type(self.exclude_ai) is not bool:
            raise ValueError('invalid ranking selection')
        if self.date is not None:
            if type(self.date) is not str or len(self.date)!=8 or not self.date.isascii() or not self.date.isdecimal():raise ValueError('invalid date')
            datetime.strptime(self.date,'%Y%m%d')
        if self.r18 and self.mode not in {'daily','weekly'} and not self.tag:raise ValueError('mode does not support R18')
        if type(self.tag) is not str or len(self.tag)>256 or any(ord(c)<32 or ord(c)==127 for c in self.tag):raise ValueError('invalid tag')
    @property
    def effective_mode(self):return self.mode+'_r18' if self.r18 else self.mode

@dataclass(frozen=True)
class RankingItem:
    record: RemoteBookmark
    rank: int|None=None
    previous_rank: int|None=None
    rating_count: int|None=None
    view_count: int|None=None
    ai_type: int|None=None
    unavailable: bool=False

@dataclass(frozen=True)
class RankingPage:
    query: RankingQuery
    page: int
    items: tuple[RankingItem,...]
    exhausted: bool
    order_label: str
    page_session: object=field(default=None,repr=False,compare=False)
    route: str='own'
    next_offset: int|None=None
    borrow_epoch: int|None=None

def _number(value,*,default=None):
    if value is None:return default
    if type(value) is not int or value<0:raise ValueError('invalid numeric field')
    return value

def _public_wire_number(value,*,minimum,maximum):
    # ranking.php uses canonical ASCII decimal strings for illust_type and
    # illust_page_count. Other counts/ranks retain their strict int contract.
    # Do not use permissive int() on arbitrary JSON, whitespace, booleans,
    # Unicode digits, signs, floats, leading zeroes or unbounded strings.
    if type(value) is str:
        if (not 1<=len(value)<=4 or not value.isascii() or not value.isdecimal()
                or len(value)>1 and value[0]=='0'):
            raise ValueError('invalid public numeric field')
        value=int(value)
    if type(value) is not int or not minimum<=value<=maximum:
        raise ValueError('invalid public numeric field')
    return value

def _text(value):
    if type(value) is not str or any(ord(c)<32 or ord(c)==127 for c in value):raise ValueError('invalid text')
    return value

def parse_item(raw,query):
    if type(raw) is not dict:raise ValueError('invalid ranking row')
    if raw.get('is_masked') or raw.get('isMasked'):return None
    search=bool(query.tag)
    wid=positive_id(raw.get('id') if search else raw.get('illust_id'))
    aid=positive_id(raw.get('user_id'))
    if wid is None or aid is None:raise ValueError('invalid identity')
    tags=raw.get('tags',[])
    if type(tags) is not list or any(type(t) is not str for t in tags):raise ValueError('invalid tags')
    count=_number(raw.get('page_count'),default=1)
    known='page_count' in raw
    if not search and 'illust_page_count' in raw:
        wire_count=_public_wire_number(raw['illust_page_count'],minimum=1,maximum=1000)
        if known and (type(raw['page_count']) is not int or count!=wire_count):
            raise ValueError('conflicting public page counts')
        count,known=wire_count,True
    if not 1<=count<=1000:raise ValueError('invalid page count')
    raw_type=raw.get('illust_type')
    if not search and raw_type is not None:
        typ=_public_wire_number(raw_type,minimum=0,maximum=2)
    else:
        typ=_number(raw_type,default={'illust':0,'manga':1,'ugoira':2}[query.content])
    if typ not in (0,1,2):raise ValueError('invalid artwork type')
    restriction=_number(raw.get('x_restrict'),default=1 if query.r18 else None if search else 0)
    record=RemoteBookmark(wid,'illustration','show',_text(raw.get('title','')),aid,
        _text(raw.get('user_name','')),tuple(_text(t) for t in tags),
        thumbnail_url(raw.get('thumbnail_url') if search else raw.get('url')),
        '',count,typ,restriction,page_count_known=known)
    return RankingItem(record,
        None if search else _number(raw.get('rank')),
        None if search else _number(raw.get('yes_rank')),
        None if search else _number(raw.get('rating_count')),
        None if search else _number(raw.get('view_count')),
        _number(raw.get('ai_type')))


def parse_novel_item(raw):
    """Keep novel IDs and cover thumbnails in their own verified namespace.

    Only one public daily schema is observed. ai_type is an *uninterpreted*
    string until the independent type/flag comparison establishes semantics.
    """
    if type(raw) is not dict:
        raise ValueError('invalid novel ranking row')
    wid, aid = raw.get('id'), raw.get('user_id')
    if (type(wid) is not str or type(aid) is not str
            or positive_id(wid) != wid or positive_id(aid) != aid
            or wid.startswith('0') or aid.startswith('0')):
        raise ValueError('invalid novel ranking identity')
    rank = _number(raw.get('rank'))
    if rank is None or rank < 1:
        raise ValueError('invalid novel ranking rank')
    bookmarks = _number(raw.get('bookmark_count'))
    if bookmarks is None:
        raise ValueError('invalid novel bookmark count')
    title, author = _text(raw.get('title')), _text(raw.get('user_name'))
    if len(title)>512 or len(author)>512:
        raise ValueError('invalid novel ranking text')
    tags = raw.get('tag_a')
    if (type(tags) is not list or len(tags)>100 or any(
            type(value) is not str or len(value)>128 for value in tags)):
        raise ValueError('invalid novel ranking tags')
    tags = tuple(_text(value) for value in tags)
    thumbnail = raw.get('url')
    if type(thumbnail) is not str:
        raise ValueError('invalid novel cover')
    if thumbnail=='https://s.pximg.net/common/images/limit_unviewable_s.png':
        # Known public visibility mask; never expose its ID/title or issue a
        # download for the masked work. No broad s.pximg.net allowlist.
        return None
    if not thumbnail:
        raise ValueError('novel cover unavailable')
    thumbnail = thumbnail_url(thumbnail)
    created = _text(raw.get('create_date', ''))
    if len(created)>128:
        raise ValueError('invalid novel date')
    restrict = raw.get('restrict')
    x_restrict = raw.get('x_restrict')
    if (type(restrict) is not str or not restrict.isascii() or
            not restrict.isdecimal() or
            type(x_restrict) is not str or not x_restrict.isascii() or
            not x_restrict.isdecimal() or int(x_restrict) not in (0,1,2)):
        raise ValueError('invalid novel restriction flags')
    ai_type=raw.get('ai_type')
    # Observed dated-daily: 1 visible / 0 masked; weekly_ai: 2.
    # No artwork get_work_info fallback (different ID namespace). Unknowns
    # must not be advertised as non-AI or silently indexed as viewable.
    if type(ai_type) is not str or ai_type not in ('1','2'):
        raise ValueError('invalid novel AI flag')
    record = RemoteBookmark(wid,'novel','show',title,aid,author,tags,thumbnail,
                            created,1,None,int(x_restrict))
    return RankingItem(record,rank,None,bookmarks,None,int(ai_type))

def sorted_items(items,sort='rank',*,borrowed=False):
    if sort not in SORTS:raise ValueError('invalid ranking sort')
    if sort=='rank':return tuple(sorted(items,key=lambda i:i.rank or 0))
    if borrowed:
        def metric(item):
            if sort=='momentum':
                return None if item.previous_rank is None else (
                    item.previous_rank-item.rank if item.previous_rank else 10**9)
            return getattr(item,sort)
        # Retain source order for unknown values, including when no row has the metric.
        return tuple(sorted(items,key=lambda item: (
            (value := metric(item)) is not None, value),reverse=True))
    if sort=='momentum':return tuple(sorted(items,key=lambda i:10**9 if not i.previous_rank else i.previous_rank-(i.rank or 0),reverse=True))
    return tuple(sorted(items,key=lambda i:getattr(i,sort) or 0,reverse=True))

def merge_pages(previous,page):
    if previous is not None and (previous.query!=page.query or page.page!=previous.page+1
            or previous.route!=page.route):raise ValueError('stale ranking page')
    if previous is None and page.page!=1:raise ValueError('missing ranking first page')
    rows={i.record.work_id:i for i in (() if previous is None else previous.items)}
    for item in page.items:
        wid = item.record.work_id
        existing = rows.get(wid)
        if existing is None:
            rows[wid] = item
        elif item.unavailable and not existing.unavailable:
            rows[wid] = replace(item, rank=existing.rank)
    return replace(page,items=tuple(rows.values()))

class RankingSource:
    def __init__(self,reader,vault=None):self.reader=reader;self.vault=vault
    @staticmethod
    def _own_note(query):
        if not query.tag:
            return '本人の Cookie で公式ランキングを先頭から開きます。'
        note = own_search_note('popular_desc', 0)
        if query.date:
            note += ' タグ検索ではランキングの日付は適用されません。'
        if query.content != 'illust':
            note += ' 本人のタグ検索では作品種別を絞り込めません。'
        return note

    def fetch(self,query,page=1,*,previous=None,own_once=False,borrow_only=False,read_checkpoint=None):
        if not isinstance(query,RankingQuery) or type(page) is not int or not 1<=page<=1000:raise ValueError('invalid ranking request')
        # Do not silently route novel tags to search_illusts; R-18 mode syntax
        # for the dedicated novel endpoint has not been observed.
        if query.content=='novel' and (query.tag or query.r18):
            raise RankingUnavailable()
        scoped = bool(query.tag or (query.date and query.content=='illust'))
        borrowable = bool(query.tag or query.content=='illust')
        if previous is not None and (previous.query!=query or previous.exhausted or page!=previous.page+1):
            raise RankingReadFailed('stale-page')
        if own_once and (not borrowable or self.reader is None or page!=1 or previous is not None or borrow_only):
            raise RankingReadFailed('stale-page')
        route = 'own'
        try:
            deadline=time.monotonic()+MAX_OPERATION_SECONDS
            enabled = borrow_enabled(self.vault)
            if (enabled or borrow_only) and not borrowable:
                raise RankingUnavailable('この作品種別の公式ランキングは借用プレミアムに対応していません。借用を OFF にして取得してください。', code='borrow-unsupported')
            if previous is not None:
                route = previous.route
                if borrow_only and route != 'borrowed':
                    raise VaultError('stale-page')
                if route == 'own' and enabled:
                    raise VaultError('stale-page')
            elif own_once:
                route = 'own-once'
            elif enabled or borrow_only:
                route = 'borrowed'
            if route == 'borrowed':
                try:
                    if not enabled:
                        raise VaultError('premium-disabled')
                    require_borrow_ready(self.vault)
                    epoch = self._borrow_epoch()
                    if previous is not None and previous.borrow_epoch != epoch:
                        raise VaultError('stale-page')
                    vault = self.vault

                    def check_session():
                        if self.vault is not vault or not borrow_enabled(vault) or self._borrow_epoch() != epoch:
                            raise VaultError('stale-page')
                        if read_checkpoint is not None:
                            read_checkpoint()

                    with (read_deadline_scope(deadline),
                          request_scope(checkpoint=check_session, before_send=check_session,
                                        allow_retry=False, wait_for_local_read_gate=True)):
                        if read_checkpoint is not None:
                            read_checkpoint()
                        result = replace(self._borrowed_page(query,page,previous), borrow_epoch=epoch)
                        if read_checkpoint is not None:
                            read_checkpoint()
                    self.require_current(result)
                    return result
                except VaultError as error:
                    raise borrow_failure(self.vault,error,self.reader,self._own_note(query)) from None
            reader, vault = self.reader, self.vault

            def check_own_route():
                if (self.reader is not reader or self.vault is not vault or getattr(reader, '_closed', False)
                        or route == 'own' and borrow_enabled(vault)):
                    raise VaultError('stale-page')
                if read_checkpoint is not None:
                    read_checkpoint()
            if read_checkpoint is not None:
                read_checkpoint()
            with (own_read_scope(self.vault,explicit=route=='own-once'),
                  request_scope(checkpoint=check_own_route, before_send=check_own_route,
                                wait_for_local_read_gate=True)):
                return self._own_page(query,page,deadline,route,scoped or route=='own-once')
        except (BorrowedReadUnavailable, RankingUnavailable, ManagedNetworkStopped):
            raise
        except Exception as error:
            if isinstance(error, HTTPStatusRejected) and getattr(error, 'process_rate_stopped', False):
                raise
            status=getattr(error,'status_code',None)
            if status is None:status=getattr(getattr(error,'response',None),'status_code',None)
            if status==404 and not query.tag:
                if page>1:return RankingPage(query,page,(),True,
                    '公式小説ランキング · 評価数=ブックマーク数' if query.content=='novel'
                    else '公式ランキング（本人の経路）' if scoped else '公式ランキング',route=route)
                raise RankingUnavailable() from None
            # Keep the known refusal type for display; preserve the same error boundary.
            from .managed_network_stop_transport import StaleCredentialReader
            display_refusal = error if (isinstance(error, VaultError) or (
                isinstance(error, ManagedNetworkGateStorageError)
                and not isinstance(error, StaleCredentialReader))) else None
            raise RankingReadFailed(getattr(error,'code',None), display_refusal=display_refusal) from None

    def _own_page(self,query,page,deadline,route,scoped):
        if query.tag and page!=1:raise RankingUnavailable()
        self.reader.require_identity()
        from .request_policy import interactive_lane
        # the ranking screen's fetch is screen-driven: original ranking_tab.py:1024 uses lane="interactive"
        if query.content=='novel':
            with interactive_lane():
                raw=self.reader.get_novel_ranking(mode=query.mode,page=page,date=query.date)
        elif query.tag:
            # original ranking_tab.py:1117 leaves the lane unspecified (background) for tag search
            packet=self.reader.search_illusts(query.tag,page=1,order='date_d',mode='r18' if query.r18 else 'safe')
            if type(packet) is not dict or type(packet.get('works')) is not list:raise ValueError('invalid search response')
            raw=packet['works']
        else:
            with interactive_lane():
                raw=self.reader.get_ranking(mode=query.effective_mode,content=query.content,page=page,date=query.date)
        if type(raw) not in (list,tuple):raise ValueError('invalid ranking response')
        rows=[]
        novel_ids=set()
        if query.content=='novel' and len(raw)>50:
            raise ValueError('novel ranking page too large')
        for value in raw:
            if time.monotonic()>deadline:raise RankingReadFailed()
            item=parse_novel_item(value) if query.content=='novel' else parse_item(value,query)
            if item is None:continue
            if query.content=='novel':
                if item.record.work_id in novel_ids:
                    raise ValueError('duplicate novel ranking ID')
                novel_ids.add(item.record.work_id)
            if query.exclude_ai:
                ai=item.ai_type
                if ai is None:
                    try:
                        detail = self.reader.get_work_info(item.record.remote_id)
                    except HTTPStatusRejected as error:
                        if error.status_code != 404:
                            raise
                        ai = 0  # Flet uses 0 for an unavailable detail and excludes only 2.
                    else:
                        ai = _number(detail.get('ai_type'))
                        if ai is None:raise ValueError('AI classification unavailable')
                if ai==2:continue
            rows.append(item)
        if time.monotonic()>deadline:raise RankingReadFailed()
        return RankingPage(query,page,tuple(rows),bool(query.tag) or len(raw)==0,
            ('公式小説ランキング · 評価数=ブックマーク数 · 閲覧数/伸びしろ未取得'
             if query.content=='novel' else
             '新着順のみ（非プレミアムのため人気順は使えません）' if query.tag
             else '公式ランキング（本人の経路）' if scoped
             else '公式ランキング'),route=route)

    def _borrow_epoch(self):
        epoch = getattr(self.vault,'viewer_read_epoch',None)
        return epoch() if callable(epoch) else None

    def require_current(self, page):
        enabled = borrow_enabled(self.vault)
        if page.route == 'borrowed':
            if not enabled or page.borrow_epoch != self._borrow_epoch():
                raise VaultError('stale-page')
            validate_session = getattr(self.vault,'require_current_page_session',None)
            if page.page_session is not None and validate_session is not None:
                validate_session(page.page_session)
        elif page.route == 'own' and enabled:
            raise VaultError('stale-page')

    def _borrowed_page(self,query,page,previous):
        from .personal_ranking import normalize_item
        paging = {}
        if getattr(self.vault,'supports_page_sessions',False):
            paging['with_page_session'] = True
            if page > 1 and (previous is None or previous.page_session is None):
                raise VaultError('paging-account-unavailable')
        if previous is not None and previous.page_session is not None:
            paging['page_session'] = previous.page_session
        offset = (page-1)*30
        if query.tag:
            packet = self.vault.search(query.tag,0,sort='popular_desc',
                r18=query.r18,exclude_ai=query.exclude_ai,offset=offset,**paging)
            label = borrowed_search_order_label('popular_desc')
            kind = {'illust':0,'manga':1,'ugoira':2}[query.content]
            rows = tuple(normalize_item(raw)['item'] for raw in packet['illusts'])
            rows = tuple(item for item in rows if item.record.illustration_type==kind
                         and (not query.exclude_ai or item.ai_type!=2))
            return RankingPage(query,page,rows,not bool(packet.get('next_url')),label,
                               packet.get('_borrow_session'),'borrowed')

        from .external_vault_transport import RANKING, app_next_offset, ranking_params
        if page > 1 and (previous is None or previous.next_offset is None):
            raise VaultError('stale-page')
        offset = previous.next_offset if previous is not None else 0
        mode = {'daily':'day','weekly':'week','monthly':'month','rookie':'week_rookie'}[query.mode]
        if query.r18:
            mode += '_r18'
        packet = self.vault.ranking(mode=mode,date=query.date,offset=offset,**paging)
        params = ranking_params(mode=mode,date=query.date)
        next_offset = app_next_offset(packet.get('next_url'), RANKING, params, after=offset)
        session = packet.get('_borrow_session')
        if (paging.get('with_page_session') and next_offset is not None and session is None
                or paging.get('page_session') is not None and session is not paging['page_session']):
            raise VaultError('paging-account-unavailable')
        listed = {item.record.work_id for item in previous.items} if previous is not None else set()
        rows, redactions = {}, {}
        for rank, raw in enumerate(packet['illusts'], offset+1):
            item = borrowed_illustration(raw)
            if item is None:
                continue
            wid = item.record.work_id
            item = replace(item, rank=rank)
            if item.unavailable:
                redactions.setdefault(wid, item)
            if item.record.illustration_type != 0 and not (
                    item.unavailable and item.record.illustration_type is None):
                continue
            restriction = item.record.x_restrict
            if restriction is not None and bool(restriction) != query.r18:
                continue
            if query.exclude_ai and item.ai_type != 1:
                continue
            rows.setdefault(wid, item)
        # A restriction update takes precedence over a visible duplicate,
        # including when its row omits fields required by the query filters.
        for wid, redacted in redactions.items():
            if wid in rows:
                rows[wid] = replace(redacted, rank=rows[wid].rank)
            elif wid in listed:
                rows[wid] = redacted
        label = 'ランキング（借用プレミアム）'
        return RankingPage(query,page,tuple(rows.values()),next_offset is None,label,
                           session,'borrowed',next_offset)


def borrowed_illustration(raw, *, scoped_author=None, record_type=RemoteBookmark):
    """Normalize the optional parts of an App API illustration without inventing counts."""
    if type(raw) is not dict:
        return None
    wid = positive_id(raw.get('id'))
    if wid is None:
        return None
    user = raw.get('user')
    user = user if type(user) is dict else {}
    unavailable = borrowed_work_unavailable(raw)
    aid = positive_id(user.get('id'))
    if scoped_author is not None and aid is not None and aid != scoped_author:
        raise VaultError('invalid-response')
    if aid is None and not unavailable:
        return None

    def text(value):
        if isinstance(value, str) and not any(ord(c)<32 or ord(c)==127 for c in value):
            return value
        return ''

    def number(value):
        return value if type(value) is int and value >= 0 else None

    urls = raw.get('image_urls')
    thumb = ''
    if type(urls) is dict:
        for name in ('square_medium', 'medium'):
            try:
                thumb = thumbnail_url(urls.get(name))
            except ValueError:
                continue
            if thumb:
                break
    tags = raw.get('tags')
    tags = tuple(tag for entry in tags if type(entry) is dict
                 and (tag := text(entry.get('name')))) if type(tags) is list else ()
    count = number(raw.get('page_count'))
    count_known = count is not None and 1 <= count <= 1000
    kind = raw.get('type')
    kind = {'illust':0,'manga':1,'ugoira':2}.get(kind) if type(kind) is str else None
    restriction = number(raw.get('x_restrict'))
    ai = number(raw.get('illust_ai_type'))
    if unavailable:
        title = ('非公開または削除済みの作品' if raw.get('is_masked') is True
                 or raw.get('is_deleted') is True else '表示できない作品')
        record = record_type(wid, 'illustration', 'show', title, scoped_author or '',
            '', (), '', '', 1, kind, restriction if restriction in (0, 1, 2) else None,
            page_count_known=False)
        return RankingItem(record, ai_type=ai, unavailable=True)
    record = record_type(wid, 'illustration', 'show', text(raw.get('title')), aid,
        text(user.get('name')), tags, thumb, text(raw.get('create_date')),
        count if count_known else 1, kind, restriction if restriction in (0, 1, 2) else None,
        page_count_known=count_known, bookmark_count=number(raw.get('total_bookmarks')))
    return RankingItem(record, previous_rank=number(raw.get('yes_rank')),
                       rating_count=number(raw.get('rating_count')),
                       view_count=number(raw.get('total_view')), ai_type=ai)
