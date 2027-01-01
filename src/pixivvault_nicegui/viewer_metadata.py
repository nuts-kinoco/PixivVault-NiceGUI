"""Explicit viewer reads via the existing identity-bound GET client."""
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from .bookmark_remote_adapter import RemoteBookmark, borrowed_work_unavailable, positive_id, thumbnail_url


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True); self.parts=[]; self.hidden=0
    def handle_starttag(self, tag, attrs):
        if tag in ('script','style'): self.hidden += 1
        elif tag in ('br','p','div'): self.parts.append('\n')
    def handle_endtag(self, tag):
        if tag in ('script','style') and self.hidden: self.hidden -= 1
    def handle_data(self, data):
        if not self.hidden: self.parts.append(data)


def pixiv_url(identity, *, author=False):
    if not author and type(identity) is str and identity.startswith('novel:'):
        value = positive_id(identity.removeprefix('novel:'))
        return f'https://www.pixiv.net/novel/show.php?id={value}' if value else None
    value=positive_id(identity)
    return ('https://www.pixiv.net/users/' if author else 'https://www.pixiv.net/artworks/')+value if value else None


def work_id_from_pixiv_url(value):
    """Recognize the canonical Pixiv work URL in an existing search field."""
    from re import fullmatch

    pattern = r'https://www\.pixiv\.net/(?:[a-z]{2}/)?artworks/([1-9][0-9]{0,19})/?(?:[?#]\S*)?'
    match = fullmatch(pattern, value.strip())
    return match[1] if match else None


def read_details(reader, work_id, author_id):
    wid,aid=positive_id(work_id),positive_id(author_id)
    if not wid or not aid: raise ValueError('viewer identity unavailable')
    reader.require_identity()
    raw=reader.get_artwork_metadata_raw(wid,aid)
    if type(raw) is not dict or positive_id(raw.get('id'))!=wid or positive_id(raw.get('userId'))!=aid:
        raise ValueError('viewer identity changed')
    description=raw.get('description','')
    if type(description) is not str: raise ValueError('invalid description')
    text=_PlainText();text.feed(description)
    tags=raw.get('tags',[])
    if type(tags) is dict: tags=tags.get('tags',[])
    if type(tags) is not list: raise ValueError('invalid tags')
    tags=tuple(t.get('tag') if type(t) is dict else t for t in tags)
    if any(type(t) is not str for t in tags): raise ValueError('invalid tag')
    result={'description':''.join(text.parts).strip(),'tags':tags,'create_date':raw.get('createDate')}
    if result['create_date'] is not None and type(result['create_date']) is not str: raise ValueError('invalid date')
    for key in ('bookmarkCount','viewCount','width','height'):
        value=raw.get(key)
        if value is not None and (type(value) is not int or value<0):raise ValueError('invalid counter')
        result[key]=value
    return result


@dataclass(frozen=True, slots=True)
class AuthorWork(RemoteBookmark):
    unavailable: bool = False


def read_author(reader, author_id, *, on_batch=None):
    """Keep source order and missing-preview cards; never invent remote URLs."""
    aid = positive_id(author_id)
    if not aid:
        raise ValueError('invalid author')
    account = reader.require_identity()
    records, seen = [], set()

    def accept(rows, *, notify=False):
        start = len(records)
        if type(rows) not in (list, tuple):
            raise ValueError('invalid author response')
        for row in rows:
            if (type(row) is not dict or type(row.get('is_masked', False)) is not bool
                    or type(row.get('is_deleted', False)) is not bool):
                raise ValueError('author response unavailable')
            unavailable = row.get('is_masked', False) or row.get('is_deleted', False)
            wid = positive_id(row.get('id'))
            if not wid or positive_id(row.get('user_id')) != aid or wid in seen:
                raise ValueError('author identity changed')
            title, name = row.get('title', ''), row.get('user_name', '')
            tags, created = row.get('tags', []), row.get('create_date', '')
            if type(tags) is not list or any(type(v) is not str for v in [title, name, created, *tags]):
                raise ValueError('invalid author metadata')
            if any(any(ord(c) < 32 or ord(c) == 127 for c in v) for v in [title, name, created, *tags]):
                raise ValueError('invalid author metadata')
            count, kind, restriction = row.get('page_count', 1), row.get('illust_type', 0), row.get('x_restrict', 0)
            if (type(count) is not int or not 1 <= count <= 1000
                    or type(kind) is not int or kind not in (0, 1, 2)
                    or type(restriction) is not int or restriction not in (0, 1, 2)):
                raise ValueError('invalid author media')
            thumb = row.get('thumbnail_url', '')
            if type(thumb) is not str:
                raise ValueError('invalid author thumbnail')
            if thumb:
                thumb = thumbnail_url(thumb)
            if unavailable:
                title, tags, thumb = '非公開または削除済みの作品', [], ''
            records.append(AuthorWork(wid, 'illustration', 'show', title, aid, name,
                tuple(tags), thumb, created, count, kind, restriction,
                page_count_known=not unavailable and 'page_count' in row, unavailable=unavailable))
            seen.add(wid)
        if notify and len(records) != start:
            if reader.require_identity() != account:
                raise ValueError('author account identity changed')
            on_batch(tuple(records[start:]))

    read_batches = getattr(reader, 'get_user_work_batches', None)
    if on_batch is not None and callable(read_batches):
        rows = read_batches(aid, lambda chunk: accept(chunk, notify=True), lane='interactive')
        if not records:
            accept(rows)
    else:
        accept(reader.get_user_works(aid, lane='interactive'))
    if reader.require_identity() != account:
        raise ValueError('author account identity changed')
    return tuple(records)


@dataclass(frozen=True, slots=True)
class BorrowedAuthorPage:
    records: tuple[AuthorWork, ...]
    next_offset: int | None
    session: object = field(repr=False)


class BorrowedAuthorRead:
    """A single author browse with one vault generation and one paging account."""

    def __init__(self, vault, own_reader, author_id):
        self.vault = vault
        self.own_reader = own_reader
        self.author_id = positive_id(author_id)
        self.epoch = None

    def require_current(self, page=None):
        from .premium_read import VaultError, borrow_enabled
        if (not borrow_enabled(self.vault)
                or self.vault.viewer_read_epoch() != self.epoch):
            raise VaultError('stale-page')
        validate_session = getattr(self.vault, 'require_current_page_session', None)
        if page is not None and page.session is not None and validate_session is not None:
            validate_session(page.session)

    def fetch(self, previous=None, *, checkpoint):
        import time
        from .external_vault_transport import USER_ILLUSTS, app_next_offset, user_illusts_params
        from .pixiv_read_client import MAX_OPERATION_SECONDS, read_deadline_scope
        from .premium_read import VaultError, borrow_failure, require_borrow_ready
        from .ranking_source import borrowed_illustration
        from .request_policy import request_scope

        if self.author_id is None or (previous is not None and previous.next_offset is None):
            raise VaultError('stale-page')
        try:
            checkpoint()
            require_borrow_ready(self.vault)
            if self.epoch is None:
                self.epoch = self.vault.viewer_read_epoch()
            self.require_current()
            offset = previous.next_offset if previous is not None else 0
            session = previous.session if previous is not None else None
            with (read_deadline_scope(time.monotonic() + MAX_OPERATION_SECONDS),
                  request_scope(checkpoint=checkpoint, before_send=self.require_current,
                                allow_retry=False, wait_for_local_read_gate=True)):
                packet = self.vault.user_illusts(self.author_id, offset=offset,
                                                page_session=session, with_page_session=True)
            checkpoint()
            self.require_current()
            next_offset = app_next_offset(packet.get('next_url'), USER_ILLUSTS,
                                          user_illusts_params(self.author_id), after=offset)
            next_session = packet.get('_borrow_session')
            if (next_offset is not None and next_session is None
                    or session is not None and next_session is not session):
                raise VaultError('paging-account-unavailable')
            records = {}
            for raw in packet['illusts']:
                item = borrowed_illustration(raw, scoped_author=self.author_id, record_type=AuthorWork)
                if item is None:
                    continue
                record = item.record
                if item.unavailable:
                    records[record.work_id] = replace(record, unavailable=True)
                else:
                    records.setdefault(record.work_id, record)
            return BorrowedAuthorPage(tuple(records.values()), next_offset, next_session)
        except VaultError as error:
            raise borrow_failure(self.vault, error, self.own_reader,
                                 '本人の Cookie で作者の作品一覧を先頭から開きます。') from None


def author_browse_available(services, reader, author_id):
    return bool(positive_id(author_id) and
                (reader is not None or viewer_borrow_enabled(services, author_id)))


def viewer_borrow_enabled(services, work_id):
    """Fail closed if the saved borrow mode is indeterminate."""
    from .premium_read import VaultError, borrow_enabled
    if not positive_id(work_id):
        return False
    try:
        return borrow_enabled(getattr(services, 'external_vault', None))
    except VaultError:
        return True


def _optional_text(value):
    return value if type(value) is str else None


def _optional_number(value):
    return value if type(value) is int and value >= 0 else None


def _first_valid_image(urls, *variants):
    if type(urls) is dict:
        for variant in variants:
            try:
                return thumbnail_url(urls.get(variant))
            except ValueError:
                continue
    return None


def _viewer_details(raw, *, app):
    description = _optional_text(raw.get('caption' if app else 'description'))
    if description is not None:
        text = _PlainText()
        text.feed(description)
        description = ''.join(text.parts).strip()
    tags = raw.get('tags')
    if type(tags) is dict and not app:
        tags = tags.get('tags')
    if type(tags) is list:
        tag_key = 'name' if app else 'tag'
        values = (t.get(tag_key) if type(t) is dict else t for t in tags)
        tags = tuple(value for value in values if type(value) is str) or (None if tags else ())
    else:
        tags = None
    return {
        'description': description,
        'tags': tags,
        'create_date': _optional_text(raw.get('create_date' if app else 'createDate')),
        'bookmarkCount': _optional_number(raw.get('total_bookmarks' if app else 'bookmarkCount')),
        'viewCount': _optional_number(raw.get('total_view' if app else 'viewCount')),
        'width': _optional_number(raw.get('width')),
        'height': _optional_number(raw.get('height')),
    }


class ViewerRead:
    """One work and one route choice, with no account state in its metadata."""

    def __init__(self, vault, own_reader, work_id, author_id, *, restriction=None,
                 known_multiple=False, known_animation=False, own_once=False, checkpoint=None):
        from threading import RLock
        self.vault = vault
        self.own_reader = own_reader
        self.work_id = positive_id(work_id)
        self.author_id = positive_id(author_id)
        if self.work_id is None:
            raise ValueError('viewer work identity unavailable')
        self.restriction = restriction
        self.known_multiple = known_multiple
        self.known_animation = known_animation
        self.own_once = own_once
        self._checkpoint = checkpoint
        self._lock = RLock()
        self._raw = None
        self._app = False
        self._pages = None
        self._originals = None
        self.first_page = None
        self.page_count = None
        self.kind = None
        self.title = None
        self.author = None
        self.thumbnail_url = None
        self._epoch = None
        self._validation = None

    def _check(self):
        from .premium_read import VaultError
        if self._checkpoint is not None:
            self._checkpoint()
        snapshot = getattr(self.vault, 'viewer_read_epoch', None)
        if not self.own_once and snapshot is not None and self._epoch is not None:
            if self._epoch != snapshot():
                raise VaultError('stale-session')

    def _run(self, operation, *, max_seconds=None):
        import time
        from .pixiv_read_client import MAX_OPERATION_SECONDS, read_deadline_scope
        from .premium_read import (VaultError, borrow_enabled, borrow_failure, own_read_scope,
                                   require_borrow_ready)
        from .request_policy import request_scope
        seconds = MAX_OPERATION_SECONDS if max_seconds is None else max_seconds
        with self._lock, read_deadline_scope(time.monotonic() + seconds):
            self._check()
            self._validation = None
            try:
                if not self.own_once and self._epoch is None:
                    if not borrow_enabled(self.vault):
                        raise VaultError('premium-disabled')
                    require_borrow_ready(self.vault)
                    snapshot = getattr(self.vault, 'viewer_read_epoch', None)
                    self._epoch = snapshot() if snapshot is not None else None
                with (request_scope(checkpoint=self._check, allow_retry=False, wait_for_local_read_gate=True),
                      own_read_scope(self.vault, explicit=self.own_once)):
                    value = operation()
                    self._check()
                    return value
            except VaultError as error:
                if self.own_once:
                    raise
                diagnostic_codes = ('public-illust-unavailable', 'premium-read-rejected', 'invalid-response',
                                    'viewer-read-bad-request', 'viewer-work-unavailable')
                if error.code in diagnostic_codes:
                    import json
                    import logging
                    logging.getLogger(__name__).warning(json.dumps({
                        'event': 'borrowed_viewer_read_failed', 'reason': error.code,
                        'check': self._validation or 'route',
                    }, separators=(',', ':')))
                raise borrow_failure(self.vault, error, self.own_reader, '',
                                     extra_codes=diagnostic_codes) from None

    def _load_detail(self):
        from .premium_read import VaultError
        if self._raw is not None:
            return
        app = self.restriction in (1, 2)
        if self.own_once:
            self.own_reader.require_identity()
            if self.author_id is None:
                candidate = self.own_reader.get_discovery_work(self.work_id)
                self.author_id = positive_id(candidate.get('user_id'))
            raw = self.own_reader.get_artwork_metadata_raw(self.work_id, self.author_id)
            app = False
        elif not app:
            try:
                self._validation = 'public-detail-envelope'
                raw = self.vault.public_illust(self.work_id)
                if (raw is None or raw == {} or (type(raw) is dict
                        and (raw.get('isMasked') is True or raw.get('xRestrict') in (1, 2)
                             or (self.restriction is None and raw.get('pageCount') == 1
                                 and not raw.get('urls') and raw.get('illustType') != 2
                                 and not self.known_animation)))):
                    raise VaultError('public-illust-unavailable')
            except VaultError as error:
                if self.restriction is not None or error.code != 'public-illust-unavailable':
                    raise
                app = True
        if app:
            self._validation = 'app-detail-envelope'
            raw = self.vault.illust_detail(self.work_id)
        self._validation = 'work-id'
        if (type(raw) is not dict
                or positive_id(raw.get('id') if app else raw.get('id', raw.get('illustId'))) != self.work_id
                or not app and 'illustId' in raw and positive_id(raw['illustId']) != self.work_id):
            raise VaultError('invalid-response')
        if app and borrowed_work_unavailable(raw):
            raise VaultError('borrow-unsupported')
        author = raw.get('user') if app else {'id': raw.get('userId'), 'name': raw.get('userName')}
        aid = positive_id(author.get('id')) if type(author) is dict else None
        self._validation = 'author-id'
        if self.author_id is not None and aid is not None and aid != self.author_id:
            raise VaultError('invalid-response')
        self.author_id = aid or self.author_id
        self.author = _optional_text(author.get('name')) if type(author) is dict else None
        self.title = _optional_text(raw.get('title'))
        self._remember_thumbnail(raw.get('image_urls' if app else 'urls'))
        kind = ({'illust': 0, 'manga': 1, 'ugoira': 2}.get(_optional_text(raw.get('type')))
                if app else _optional_number(raw.get('illustType')))
        self.kind = kind if kind in (0, 1, 2) else (2 if self.known_animation else None)
        self._app = app
        self._raw = raw

    def _remember_thumbnail(self, urls):
        if not self.thumbnail_url:
            self.thumbnail_url = _first_valid_image(urls, 'square_medium', 'small', 'thumb', 'mini', 'medium')

    def details(self):
        raw = self._raw
        if raw is not None:
            self._check()
            return _viewer_details(raw, app=self._app)

        def read():
            self._load_detail()
            return _viewer_details(self._raw, app=self._app)
        return self._run(read)

    def _load_pages(self):
        from .pixiv_read_client import MAX_ARTWORK_PAGES
        from .premium_read import VaultError
        if self._pages is not None:
            return
        if self.own_once:
            if self.known_animation or self.kind == 2:
                self.kind = 2
                return
            self._pages = self.own_reader.get_artwork_pages(self.work_id)
            return
        count = None
        if self.known_multiple and self.restriction == 0 and not self.known_animation and self._raw is None:
            # The page response already contains the first image and every
            # subsequent URL. Leave description/counters to the details pane.
            self._validation = 'public-pages-envelope'
            rows = self.vault.public_illust(self.work_id, pages=True)
            url_key, view_key = 'urls', 'regular'
        else:
            self._load_detail()
            raw = self._raw
            if self.kind == 2:
                return
            if self._app:
                count = _optional_number(raw.get('page_count'))
                rows = raw.get('meta_pages')
                url_key, view_key = 'image_urls', 'large'
                if (not rows and count in (None, 1)):
                    urls = raw.get('image_urls')
                    urls = dict(urls) if type(urls) is dict else {}
                    single = raw.get('meta_single_page')
                    if type(single) is dict:
                        original = _first_valid_image(single, 'original_image_url')
                        if original:
                            urls['original'] = original
                    rows = [{'image_urls': urls}]
            else:
                count = _optional_number(raw.get('pageCount'))
                url_key, view_key = 'urls', 'regular'
                # A detail can have only thumbnail variants. The original
                # viewer reads /pages for the regular image even for one page.
                self._validation = 'public-pages-envelope'
                if count == 1 and _first_valid_image(raw.get('urls'), 'regular', 'original'):
                    rows = [raw]
                else:
                    rows = self.vault.public_illust(self.work_id, pages=True)
        self._validation = 'page-count'
        if (type(rows) is not list or not 1 <= len(rows) <= MAX_ARTWORK_PAGES
                or count is not None and len(rows) != count):
            raise VaultError('invalid-response')
        pages, originals = [], []
        for row in rows:
            self._validation = 'page-shape'
            urls = row.get(url_key) if type(row) is dict else None
            if type(urls) is not dict:
                raise VaultError('invalid-response')
            self._remember_thumbnail(urls)
            original = _first_valid_image(urls, 'original')
            view = _first_valid_image(urls, view_key) or original
            self._validation = 'page-url'
            if view is None:
                raise VaultError('invalid-response')
            pages.append(view)
            originals.append(original)
        self._validation = 'duplicate-page'
        if len(set(pages)) != len(pages):
            raise VaultError('invalid-response')
        self._validation = 'first-page'
        if self.first_page is not None and pages[0] != self.first_page:
            raise VaultError('invalid-response')
        self._pages = tuple(pages)
        self._originals = tuple(originals)

    def prepare_pages(self, page_no):
        """A Web detail can start page 0 before the full URL list is ready."""
        from .pixiv_read_client import MAX_ARTWORK_PAGES

        def read():
            can_read_pages_first = (self.known_multiple and self.restriction == 0
                                    and not self.known_animation and self._raw is None)
            if (page_no == 0 and self._pages is None and not self.own_once
                    and self.restriction in (None, 0) and not can_read_pages_first):
                self._load_detail()
                count = _optional_number(self._raw.get('pageCount'))
                urls = self._raw.get('urls')
                if (not self._app and self.kind != 2 and count is not None
                        and 1 < count <= MAX_ARTWORK_PAGES and type(urls) is dict):
                    self.first_page = _first_valid_image(urls, 'regular')
                    if self.first_page is not None:
                        self.page_count = count
                        return (self.first_page,)
            self._load_pages()
            self.page_count = len(self._pages) if self._pages is not None else 1
            return self._pages
        return self._run(read)

    def get_artwork_pages(self, work_id):
        if work_id != self.work_id:
            raise ValueError('viewer work identity changed')

        def read():
            self._load_pages()
            return self._pages
        return self._run(read)

    def get_artwork_original_pages(self, work_id):
        if work_id != self.work_id:
            raise ValueError('viewer work identity changed')
        if self.own_once:
            return self._run(lambda: self.own_reader.get_artwork_original_pages(work_id))
        def read():
            self._load_pages()
            if not self._originals or not all(self._originals):
                raise ValueError('original images unavailable')
            return self._originals
        return self._run(read)

    def get_ugoira_manifest(self, work_id):
        from .media_parity_policy import MediaPayloadRejected, parse_ugoira_manifest
        from .premium_read import VaultError
        if work_id != self.work_id:
            raise ValueError('viewer work identity changed')

        def read():
            if self.own_once:
                return self.own_reader.get_ugoira_manifest(work_id)
            self._validation = 'animation-manifest'
            raw = self.vault.ugoira_metadata(work_id)
            urls = raw.get('zip_urls') if type(raw) is dict else None
            for variant in ('original', 'medium'):
                url = _first_valid_image(urls, variant)
                if url is None:
                    continue
                path, separator, query = url.partition('?')
                suffix = '_ugoira600x600.zip'
                if variant == 'medium' and path.endswith(suffix):
                    url = path[:-len(suffix)] + '_ugoira1920x1080.zip' + separator + query
                try:
                    return parse_ugoira_manifest(
                        {'originalSrc': url, 'frames': raw.get('frames')}, work_id=work_id)
                except MediaPayloadRejected:
                    continue
            raise VaultError('invalid-response')
        return self._run(read)

    def get_ugoira_archive(self, manifest):
        from .pixiv_read_client import LARGE_MEDIA_MAX_SECONDS
        if manifest.work_id != self.work_id:
            raise ValueError('viewer work identity changed')
        if self.own_once:
            return self._run(lambda: self.own_reader.get_ugoira_archive(manifest),
                             max_seconds=LARGE_MEDIA_MAX_SECONDS)
        return self._run(lambda: self.images.get_ugoira_archive(manifest.archive_url),
                         max_seconds=LARGE_MEDIA_MAX_SECONDS)

    def require_current_view(self):
        self._check()

    @property
    def pages_complete(self):
        return self._pages is not None

    def get_display_image_bytes(self, url):
        from .request_policy import request_scope
        with request_scope(checkpoint=self._check, allow_retry=False):
            self._check()
            data = self.images.get_display_image_bytes(url)
            self._check()
            return data

    def get_image_bytes(self, url):
        return self.get_display_image_bytes(url)

    @property
    def supports_original(self):
        if self.first_page is not None and self._originals is None:
            return _first_valid_image(self._raw.get('urls'), 'original') is not None
        return self.own_once or bool(self._originals and all(self._originals))
