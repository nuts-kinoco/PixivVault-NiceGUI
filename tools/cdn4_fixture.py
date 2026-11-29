"""Synthetic data and fake wire shared by the two bulk-screen servers."""

import io
import json
import re
import time
from collections import Counter
from datetime import datetime
from threading import Lock
from urllib.parse import parse_qs, urlsplit

AUTHORS, WORKS, RANK, AUTHOR, BOOKMARKS, SAVED = 400, 30000, 200, 300, 250, 300
IDENTITY = '55'
SAVED_FIRST = 100000
RANK_FIRST, AUTHOR_FIRST, BOOKMARK_FIRST, RECOMMEND_FIRST = 400000, 500000, 600000, 700000


def title(wid):
    return f'Bulk Work {wid}'


def url(wid):
    return f'https://i.pximg.net/img-original/img/2026/10/22/00/00/00/{wid}_p0.jpg'


def artwork(wid, *, uid=IDENTITY, tag='bulk'):
    return dict(id=str(wid), userId=uid, userName='Bulk Remote', title=title(wid),
                illustType=0, pageCount=1, url=url(wid), tags=[tag], xRestrict=0,
                aiType=1, width=320, height=240, createDate='2026-10-22T00:00:00+09:00')


def seed(base):
    from PIL import Image, ImageDraw
    from pixivvault_nicegui.legacy.database import Database

    library = base / 'library'
    library.mkdir()
    images = library / 'Images'
    folder = images / 'Bulk Author 000(30000)'
    folder.mkdir(parents=True)
    frame = Image.new('RGB', (320, 240), (37, 109, 193))
    draw = ImageDraw.Draw(frame)
    draw.rectangle((18, 18, 302, 222), outline=(231, 222, 33), width=8)
    stream = io.BytesIO()
    frame.save(stream, format='JPEG', quality=82)
    payload = stream.getvalue()
    (base / 'image.jpg').write_bytes(payload)
    authors = [(str(30000 + i), f'Bulk Author {i:03d}') for i in range(AUTHORS)]
    works = []
    for i in range(WORKS):
        number = SAVED_FIRST + i
        index = 0 if i < SAVED else 1 + ((i - SAVED) % (AUTHORS - 1))
        uid = authors[index][0]
        stamp = '2026-10-23' if index == 0 else '2026-10-22'
        works.append((str(number), title(number), 1, '["bulk"]', uid, 'illust', stamp, stamp, '{}'))
        if index == 0:
            (folder / f'{title(number)}({number})_1.jpg').write_bytes(payload)

    path = library / 'fixture.sqlite'
    db = Database(path, sandbox_root=library)
    stamp = datetime.now().isoformat()
    db.set_setting('save_path', str(images))
    db.set_setting('last_sync_date', stamp)
    db.set_setting('bookmark_cache_fetched_at', stamp)
    db.set_setting('download_interval', '0.6')
    db.set_setting('embed_auto_on_download', '0')
    db.set_setting('recommend_section_order', '["superlike","trend_added","trend","certain","boosted"]')
    db.set_setting('recommend_trend_added_tags', '[{"tag":"bulk-added","display":"bulk-added"}]')
    with db.conn as conn:
        conn.executemany('INSERT INTO following_users(user_id,name) VALUES (?,?)', authors)
        conn.executemany('INSERT INTO works(work_id,title,page_count,tags,user_id,content_type,'
                         'create_date,last_backup,work_meta) VALUES (?,?,?,?,?,?,?,?,?)', works)
        conn.execute('INSERT INTO discovery_preference(tag, display_tag, superlike_count) '
                     'VALUES (?,?,?)', ('bulk', 'bulk', 40))
        for number in range(RECOMMEND_FIRST, RECOMMEND_FIRST + 36):
            conn.execute('INSERT INTO discovery_swipe_history(work_id,verdict,judged_at,source,author_id,tags) '
                         'VALUES (?,\'superLike\',?,\'ranking\',?,\'[]\')', (str(number), stamp, IDENTITY))
            conn.execute('INSERT INTO superlike_info_cache(work_id,title,user_id,user_name,thumbnail_url,fetched_at) '
                         'VALUES (?,?,?,?,?,?)', (str(number), title(number), IDENTITY, 'Bulk Remote', url(number), stamp))
    db.save_bookmark_remote_cache([
        dict(id=str(number), title=title(number), user_id=IDENTITY, user_name='Bulk Remote',
             tags=['bulk'], thumb_url=url(number), rest_type='show',
             create_date='2026-10-22', is_novel=False, x_restrict=0)
        for number in range(BOOKMARK_FIRST, BOOKMARK_FIRST + BOOKMARKS)
    ])
    db.add_boosted_author('56', 'Bulk Shelf')
    db.record_discovery_open(str(SAVED_FIRST))
    for kind, start in [('certain', 710000), ('boosted', 720000)]:
        db.save_recommend_section_carryover(kind, [dict(
            author_id='56', display_name='Bulk Shelf', tag='bulk', display='bulk',
            page=1, total=24, exhausted=True,
            works=[dict(artwork(number, uid='56'), work_id=str(number), user_id='56',
                        user_name='Bulk Shelf', thumbnail_url=url(number), page_count=1)
                   for number in range(start, start + 24)])])
    db.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    db.conn.execute('PRAGMA journal_mode=DELETE')
    assert db.conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    db.conn.close()
    return path


class Wire:
    def __init__(self, base, milliseconds):
        self.delay = milliseconds / 1000
        self.image = (base / 'image.jpg').read_bytes()
        self.lock = Lock()
        self.counts = Counter()
        self.starts = Counter()
        self.active = self.peak = 0
        self.case_active = Counter()
        self.case_peak = Counter()
        self.api_timing = []
        self.images = set()
        self.image_started = {}
        self.image_completed = {}
        self.saved_images = set()
        self.unknown = Counter()

    def report(self):
        with self.lock:
            return dict(counts=dict(self.counts), starts=dict(self.starts), peak=self.peak,
                        active=self.active, images=sorted(self.images), saved_images=sorted(self.saved_images),
                        case_peak=dict(self.case_peak), api_timing=list(self.api_timing),
                        unknown=dict(self.unknown), image_started=dict(self.image_started),
                        image_completed=dict(self.image_completed))

    def payload(self, address, params=None):
        parts = urlsplit(address)
        query = params or parse_qs(parts.query)
        query = {key: [value] if not isinstance(value, (tuple, list)) else value
                 for key, value in query.items()}
        path = parts.path
        if parts.hostname == 'i.pximg.net':
            match = re.search(r'/(\d+)_p0(?:_[\w.]+)?\.jpe?g$', path)
            if match:
                return 'cdn', self.image, match[1]
        if parts.hostname == 'www.pixiv.net':
            if path == '/':
                return 'identity', b'<meta id="meta-global-data" content=\'{"userData":{"id":"55"}}\'>', None
            if path == '/ajax/user/extra':
                return 'identity', {'error': False, 'body': {'userId': IDENTITY}}, None
            if path.endswith('/following'):
                return 'following', {'error': False, 'body': {'users': [], 'total': 0}}, None
            if path == '/ranking.php':
                page = int(query.get('p', [1])[0])
                start = (page - 1) * 50
                contents = [dict(illust_id=RANK_FIRST + i, user_id=int(IDENTITY), title=title(RANK_FIRST + i),
                                 user_name='Bulk Remote', illust_page_count=1, illust_content_type=0,
                                 url=url(RANK_FIRST + i), rank=i + 1, ai_type=1, tags=['bulk'])
                            for i in range(start, min(start + 50, RANK))]
                return 'ranking', {'contents': contents, 'next': page + 1 if page < 4 else False}, None
            if path.endswith('/profile/all'):
                uid = path.split('/')[3]
                ids = range(AUTHOR_FIRST, AUTHOR_FIRST + AUTHOR) if uid == IDENTITY else range(720000, 720024)
                return 'author_index', {'error': False, 'body': {'illusts': dict.fromkeys(map(str, ids)), 'manga': {}}}, None
            if path.endswith('/profile/illusts'):
                uid = path.split('/')[3]
                return 'author_batch', {'error': False, 'body': {'works': {
                    str(wid): artwork(wid, uid=uid) for wid in query['ids[]']}}}, None
            if '/bookmarks' in path:
                start = int(query.get('offset', [0])[0])
                limit = int(query.get('limit', [48])[0])
                total = BOOKMARKS if '/illusts/' in path and query.get('rest', ['show'])[0] == 'show' else 0
                return 'bookmarks', {'error': False, 'body': {'total': total, 'works': [
                    artwork(BOOKMARK_FIRST + i) for i in range(start, min(start + limit, total))]}}, None
            if '/ajax/search/' in path:
                start = 740000 if 'bulk-added' in address else 730000
                results = {'data': [artwork(wid, uid='57') for wid in range(start, start + 24)], 'total': 24}
                return 'recommend_search', {'error': False, 'body': {'illustManga': results, 'illust': results}}, None
            if path.endswith('/recommends'):
                works = [artwork(wid, uid='56') for wid in range(710000, 710024)]
                return 'recommend_users', {'error': False, 'body': {
                    'users': [{'userId': '56', 'name': 'Bulk Shelf'}],
                    'thumbnails': {'illust': works}}}, None
            match = re.fullmatch(r'/ajax/illust/(\d+)', path)
            if match:
                wid = match[1]
                value = artwork(wid)
                value.update(description='', urls={'small': url(wid), 'regular': url(wid)})
                return 'detail', {'error': False, 'body': value}, None
        with self.lock:
            self.unknown[re.sub(r'\d+', '#', path)] += 1
        raise ValueError('endpoint outside synthetic fixture')

    def call(self, address, params=None):
        kind, data, work_id = self.payload(address, params)
        started = time.perf_counter()
        case = None
        if work_id is not None:
            wid = int(work_id)
            for first, count, group in (
                (RANK_FIRST, RANK, 'ranking'), (AUTHOR_FIRST, AUTHOR, 'author'),
                (BOOKMARK_FIRST, BOOKMARKS, 'bookmarks'), (RECOMMEND_FIRST, 40100, 'recommend'),
            ):
                if first <= wid < first + count:
                    case = group
                    break
        with self.lock:
            self.starts[kind] += 1
            if work_id is not None:
                self.image_started.setdefault(work_id, time.perf_counter())
                self.active += 1
                self.peak = max(self.peak, self.active)
                if case is not None:
                    self.case_active[case] += 1
                    self.case_peak[case] = max(self.case_peak[case], self.case_active[case])
        time.sleep(self.delay)
        with self.lock:
            self.counts[kind] += 1
            if work_id is not None:
                self.image_completed.setdefault(work_id, time.perf_counter())
                self.images.add(work_id)
                self.active -= 1
                if case is not None:
                    self.case_active[case] -= 1
            else:
                self.api_timing.append((kind, started, time.perf_counter()))
        return data if isinstance(data, bytes) else json.dumps(data).encode('utf-8')

    def nice(self, request, *_):
        if urlsplit(request.full_url).hostname == 'i.pximg.net':
            assert not request.has_header('Cookie')
        return self.call(request.full_url)

    def flet(self, session, address, params=None, **kwargs):
        from requests import Response

        response = Response()
        response._content = self.call(address, params)
        response.status_code = 200
        response.url = address
        response.encoding = 'utf-8'
        return response
