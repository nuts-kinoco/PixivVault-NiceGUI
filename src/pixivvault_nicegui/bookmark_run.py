"""The bookmark run ("マイブックマーク" の実行 1 回) as the batch engine sees it.

The original's `download_bookmarks` walks the public list, then the private one, saves every bookmark that is
new, and never touches `last_downloaded`. The engine reuses its per-author rows for this: one row per chosen
visibility, under a fixed ID (`1` = 公開 / `2` = 非公開). A bookmarks run never mixes with real authors, and
the ledger never stamps a `bookmarks` run.

The native destination supports all three media owners. Isolated static-only runs retain their own scope.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .author_download import Difference

VISIBILITY_ROWS = {'show': '1', 'hide': '2'}
ROW_VISIBILITY = {row: name for name, row in VISIBILITY_ROWS.items()}
VISIBILITY_LABELS = {'show': '公開ブックマーク', 'hide': '非公開ブックマーク'}


@dataclass(frozen=True, slots=True)
class BookmarkCandidate:
    """One bookmark seen in a listing. Shaped like `AuthorMediaCandidate` for the engine's queue."""
    work_id: str
    author_id: str
    title: str
    visibility: str
    difference: Difference
    record: object = field(default=None, repr=False, compare=False)
    kind: str = 'illustration'
    page_count: int = 1
    update_date: str = ''
    prior_token: object = None
    work_type: int = 0
    scope: object = field(default=None, repr=False, compare=False)
    local_projection: str | None = None

    @property
    def key(self):
        return self.work_id if self.kind == 'illustration' else self.kind + ':' + self.work_id

    @property
    def eligible(self):
        return self.difference in (Difference.NEW, Difference.UPDATED, Difference.RESTORED, Difference.MISSING)


def classify_native(records, services):
    from .retained_save import retained_save
    storage = getattr(services.managed_downloads, 'author_storage', None)
    out = []
    skipped = 0
    for record in records:
        aid, wid = record.author_id, record.remote_id
        kind = ('novel' if record.kind == 'novel' else
                'ugoira' if record.illustration_type == 2 else 'illustration')
        if kind == 'illustration' and (not record.page_count_known or record.illustration_type not in (0, 1)):
            continue
        local_projection = None
        if storage and storage.author_held(aid):
            difference = Difference.UNKNOWN
        elif storage and storage._candidates(aid):
            skipped += 1
            difference = Difference.SKIPPED
        elif kind == 'novel' and getattr(services, '_novel_writer_unavailable', False):
            # Do not consult the absent writer or classify it as eligible.
            # This is a local classification hold, not a change to list scope.
            difference = Difference.UNKNOWN
        elif kind == 'illustration':
            from . import bookmark_local
            account = getattr(getattr(services, 'save_exports', None), 'account', None)
            preferences = getattr(services, 'preferences', None)
            layout = preferences.get_setting('bookmark_download_mode', 'direct') if preferences else 'direct'
            local = None
            if storage and account is not None:
                try:
                    local = bookmark_local.plan(storage, account=account, aid=aid, wid=wid,
                                                count=record.page_count, layout=layout)
                except (OSError, ValueError, RuntimeError):
                    local = bookmark_local.LocalBookmark(layout, '', (), 'unverified')
            if local and local.star_state == 'complete':
                difference = Difference.SKIPPED
            elif local and local.star_state == 'unverified':
                difference = Difference.UNKNOWN
            elif local and local.pages:
                local_projection = layout
                difference = Difference.SKIPPED  # mirrored locally, never put in the network queue
            else:
                current = services.managed_downloads.verified_saved_receipt(wid)
                retained = retained_save(services, kind, wid, aid, page_count=record.page_count,
                                         illustration_type=record.illustration_type)
                difference = (Difference.SKIPPED if current or retained else
                              storage.existing(aid, wid, record.title, record.page_count) if storage else Difference.NEW)
        else:
            fmt = media_format(services, kind)
            current = services.author_media._proof(kind, wid, fmt)
            retained = retained_save(services, kind, wid, aid, output_format=fmt)
            difference = Difference.SKIPPED if current or retained else Difference.NEW
        out.append(BookmarkCandidate(wid, aid, record.title, record.visibility, difference, record=record,
                                     kind=kind, page_count=record.page_count, work_type=record.illustration_type or 0,
                                     local_projection=local_projection))
    if skipped:
        storage.warnings['bookmark'] = f'作者ZIPがあるためブックマーク {skipped} 件をスキップしました。'
    return tuple(out)


def media_format(services, kind):
    if not getattr(services, 'preferences', None):
        return 'EPUB' if kind == 'novel' else 'gif'
    if kind == 'novel':
        return services.preferences.get_setting('novel_save_format', 'epub').upper()
    output = services.preferences.get_setting('ugoira_save_format', 'gif')
    return 'frames' if output == 'folder' else output


def classify(records, *, is_saved):
    """Candidates for the supported bookmarks: saved ones are SKIPPED, the rest NEW."""
    out = []
    for record in records:
        if (record.kind != 'illustration' or record.illustration_type not in (0, 1)
                or not getattr(record, 'page_count_known', True)):
            continue
        out.append(BookmarkCandidate(record.remote_id, record.author_id, record.title, record.visibility,
                                     Difference.SKIPPED if is_saved(record.remote_id) else Difference.NEW,
                                     record=record, page_count=record.page_count,
                                     work_type=record.illustration_type or 0))
    return tuple(out)
