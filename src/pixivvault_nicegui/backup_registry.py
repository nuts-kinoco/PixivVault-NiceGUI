"""Portable record units. Only explicitly declared, bounded path shapes may be copied.

The source-to-backup mapping preserves each owner's relative names. A future
store is not implicitly admitted: the real-layout partition test should fail
until the owner declares its durable records or explains the exclusion.
"""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
import re
from .fs_paths import native_io_path
from .author_storage import BOOKMARK_RECORD
from .legacy_zip_export import EXPORT_MARKER
from . import batch_runs, failed_record_dismissals, following_sync, discovery_sidecars

H32 = r'[0-9a-f]{32}'
H64 = r'[0-9a-f]{64}'
WID = r'[1-9][0-9]{0,19}'
TOKENS = {
    'id.json': WID + r'\.json',
    'intent': H64 + r'\.json', 'publication':H64+r'\.export\.json',
    'viewer-export':H64+r'\.viewer-export\.json', 'bookmark':H64+r'\.bookmark\.json',
    'zip-pending':H64+r'\.zip-pending\.json', 'zip-mutation':r'zip-mutation-'+H32+r'\.json',
    'hash': H64, 'bookmark-request':BOOKMARK_RECORD, 'op': H32, 'request.json': r'[^/\\:]+\.json',
    'generation': r'work-[^/\\:]+',
    'headjournal': r'active-generations-' + H32 + r'\.journal',
    'headmark': r'active-generations-' + H32 + r'\.mark',
    'viewer': 'work-' + WID + r'-(?:page-[1-9][0-9]*|gif)',
    'run': 'run-' + H32,
    'novel': 'novel-' + WID + '-' + H32,
}
def pattern(part):
    return re.compile(TOKENS[part[1:-1]] if part.startswith('<') else re.escape(part))

@dataclass(frozen=True)
class Unit:
    destination: str  # below data/
    native_target: str
    root_key: str
    records: tuple[str, ...]

    def matches(self, relative):
        parts = Path(relative).as_posix().split('/')
        return any(len(rule) == len(parts) and all(pattern(a).fullmatch(b) for a, b in zip(rule, parts))
                   for rule in (p.split('/') for p in self.records))

MANAGED_FIXED = (
    '.pixivvault-managed-pixiv-downloads.json', 'active-generations.json',
    'active-generations.head', 'active-generations.floor', 'active-generations.v5-committed',
    'active-generations.sequence-required',
)
DISMISSALS = tuple('failure-dismissals/' + name for name in
                   (failed_record_dismissals.MARKER, failed_record_dismissals.DATABASE))
UNITS = (
    Unit('storage/managed', 'artwork-originals', 'managed', MANAGED_FIXED + (
        '<headjournal>', '<headmark>', '.pixivvault-managed-metadata.sqlite3',
        'author-media.sqlite3', '.pixivvault-managed-scheduler.sqlite3',
        '.pixivvault-legacy-author-sync.sqlite3', 'outputs/<generation>/receipt.json',
        'generations/<generation>/receipt.json', '.pixivvault-observed-ai-v1/OWNER',
        '.pixivvault-observed-ai-v1/<hash>', 'quarantine/.pixivvault-managed-quarantine.json',
        'quarantine/operations/<op>/manifest.json', 'viewer-pages/.pixivvault-viewer-pages.json',
        'viewer-pages/<viewer>/receipt.json') + DISMISSALS),
    Unit('storage/author-storage', 'author-storage', 'author', ('<id.json>','<bookmark-request>')),
    Unit('storage/ai-facts', 'ai-facts', 'ai', ('id', '<hash>')),
    Unit('storage/legacy-zip-exports','legacy-zip-exports','legacy_exports',(EXPORT_MARKER,)),
    Unit('jobs/exports','export-staging','exports',(EXPORT_MARKER, 'jobs.sqlite3',
         '<intent>','<publication>','<viewer-export>','<bookmark>','<zip-pending>','<zip-mutation>',
         'archives/'+EXPORT_MARKER,'projection/'+EXPORT_MARKER)),
    Unit('storage/following', 'following-sync', 'following', (following_sync.MARKER, following_sync.DATABASE)),
    Unit('learning/discovery', 'discovery', 'discovery', ('.pixivvault-managed-discovery.json',
         'learning.sqlite3', discovery_sidecars.UNREAD.directory + '/' + discovery_sidecars.UNREAD.database)),
    Unit('learning/sandbox', 'learning-sandbox', 'learning', ('.pixivvault-synthetic-learning.json', 'learning.sqlite3')),
    Unit('learning/recommendations', 'recommendation-preferences', 'recommendations',
         ('.pixivvault-recommendations.json', 'preferences.sqlite3')),
    Unit('preferences', 'preferences', 'preferences', ('preferences.sqlite3',) + DISMISSALS),
    Unit('jobs/managed', 'artwork-originals', 'managed', ('jobs.sqlite3','requests/<request.json>')),
    Unit('jobs/sandbox', 'download-sandbox', 'sandbox', ('.pixivvault-download-sandbox.json','jobs.sqlite3','outputs/<run>/receipt.json')),
    Unit('jobs/novels', 'novels', 'novels', ('.pixivvault-novel-jobs.json', 'jobs.sqlite3',
         'novel-journal.json','exports/.pixivvault-novel-storage.json',
         'exports/outputs/<novel>/receipt.json','exports/outputs/<novel>/completion.json')),
    Unit('jobs/ugoira', 'ugoira', 'ugoira', ('.pixivvault-managed-ugoira.json','jobs.sqlite3',
         'requests/<hash>/intent.json','requests/<hash>/source-pointer.json',
         'request-incomplete/<op>/source-proof.json','media/.pixivvault-ugoira-frames.json','media/.writer.lock',
         'media/frames/<op>/receipt.json','media/frames/<op>/completion.json',
         'media/frames/<op>/ugoira_meta.json','gifs/<op>/receipt.json','gifs/<op>/completion.json',
         'mp4s/<op>/receipt.json','mp4s/<op>/completion.json')),
    Unit('jobs/batch-runs', 'batch-runs', 'batch', (batch_runs.MARKER, batch_runs.DATABASE)),
    Unit('jobs/extension-commands', 'artwork-originals/extension-commands', 'extension',
         ('extension-owner-v1','jobs.sqlite3','bindings.sqlite3')),
)

def default_batch_root(services, managed_root):
    following = getattr(services, 'following_sync_root', None)
    anchor = following if following is not None and not getattr(services, '_native_save_generation', 0) else managed_root
    return Path(anchor).parent / 'batch-runs' if anchor is not None else None

def unit_roots(services):
    from .native_profile import (ROOT_NAMES, STORAGE_FOLDER, STORAGE_MARKER, STORAGE_IDENTITY,
                                 _owned_marker, effective_native_root)
    def attr(name):
        v = getattr(services, name, None)
        return Path(v) if v is not None else None
    def effective(owner, field, fallback):
        v = getattr(getattr(services, owner, None), field, None)
        return Path(v) if v is not None else fallback
    managed = effective('managed_downloads', 'root', attr('pixiv_download_root'))
    retained = getattr(services, '_native_saved_artworks', None)
    retained_parent = getattr(retained, 'active_parent', None) if managed is None else None
    if retained_parent is not None:
        # The no-Cookie launch omits writable media roots. Use the same
        # profile-bound current save parent as the read-only library.
        from .native_saved_artworks import assert_native_saved_parent
        native = assert_native_saved_parent(retained_parent, retained.profile_scope) / STORAGE_FOLDER
        managed = native / ROOT_NAMES['pixiv_download_root']
        native_owned = True
    else:
        native = managed.parent if managed is not None and managed.parent.name == STORAGE_FOLDER else None
        native_owned = native is not None and (
            native_io_path(native / STORAGE_MARKER).is_file()
            or any(native_io_path(native / n).is_dir() for n in ('author-storage', 'ai-facts'))
        )
        if native_owned:
            _owned_marker(native_io_path(native), STORAGE_MARKER, STORAGE_IDENTITY)
    roots = dict(managed=managed, author=native/'author-storage' if native else None,
        ai=native/'ai-facts' if native else None,
        following=effective('following_sync', 'root', attr('following_sync_root')),
        discovery=effective('discovery','sandbox_root',attr('discovery_root')),
        learning=effective('learning','sandbox_root',attr('learning_sandbox')),
        recommendations=attr('recommendation_preferences_root'), preferences=attr('preferences_root'),
        sandbox=attr('download_sandbox'),
        exports=effective('save_exports','root',attr('save_export_root')),
        legacy_exports=attr('legacy_zip_export_root'),
        novels=effective('novel_jobs','root',attr('novel_fixture_root')),
        ugoira=effective('ugoira','root',attr('ugoira_root')),
        batch=effective('batch_run_ledger','root',default_batch_root(services, managed)),
        extension=effective('extension_commands','root',managed/'extension-commands' if managed else None))
    pdb = effective('preferences','path',None)
    if pdb: roots['preferences'] = pdb.parent
    if native_owned:
        # In native layouts unopened views may have no in-memory owner and no
        # constructor argument yet. The marked storage root is authoritative;
        # explicit per-service roots (including startup stores) still win.
        profile = attr('profile_root')
        if profile is None:
            profile = getattr(getattr(getattr(services,'native_profile',None),'store',None),'root',None)
        for key, field in (('following','following_sync_root'), ('discovery','discovery_root'),
                ('preferences','preferences_root'), ('recommendations','recommendation_preferences_root'),
                ('ugoira','ugoira_root'),('exports','save_export_root'),('legacy_exports','legacy_zip_export_root')):
            if roots[key] is None:
                roots[key] = effective_native_root(profile, field, native / ROOT_NAMES[field])
        if retained_parent is not None and roots['novels'] is None:
            roots['novels'] = native / ROOT_NAMES['novel_download_root']
    if roots['learning'] == roots['discovery']: roots['learning'] = None
    return roots

def files(unit, root, check_dir):
    """Read named directories only. Never traverse image trees or foreign links."""
    root = native_io_path(root)
    if not root.is_dir(): return
    check_dir(root)
    def visit(folder, rules):
        levels = {}
        for rule in rules:
            first, _, tail = rule.partition('/')
            levels.setdefault(first, []).append(tail)
        listing = None
        for part, rest in levels.items():
            if part.startswith('<'):
                if listing is None: listing = sorted(folder.iterdir(), key=lambda p:p.name)
                rx = pattern(part)
                paths = (p for p in listing if rx.fullmatch(p.name))
            else: paths = (folder/part,)
            for p in paths:
                if rest == ['']:
                    if p.exists(): yield p.relative_to(root).as_posix()
                elif p.is_dir():
                    check_dir(p)
                    yield from visit(p,rest)
    yield from visit(root,unit.records)

def kind(name):
    if name.endswith('.sqlite3'): return 'sqlite'
    if name.endswith('.json'): return 'json'
    if name.endswith('.journal'): return 'journal'
    if name.endswith('.mark'): return 'mark'
    return 'meta'

# Public inventory for the partition test. Paths outside these exclusions that
# do not match a Unit are unclassified, not eligible for backup.
EXCLUDED_ROOTS = {
    'external-vault':'credentials', 'image-cache':'rebuildable cache',
    'similarity-index':'rebuildable embeddings', 'legacy-library-copies':'separately kept originals',
}
def exclusion(relative):
    parts = Path(relative).as_posix().split('/')
    n = parts[-1]
    if parts==['ugoira','media','.writer.lock']: return None  # required on cold read
    if parts[0]=='author-storage' and re.fullmatch(WID+r'\.zipchecked',n): return 'rebuildable archive verification cache'
    # Never let a new DB silently disappear just because its parent currently
    # holds only caches/media. Unknown files remain excluded from collection
    # and UNCLASSIFIED in the inventory test, including under the vault.
    top=parts[0]
    if top=='author-storage' and len(parts)==2:
        if re.fullmatch(H32+r'\.(?:part|stage|done)',n):return 'uncommitted author publication or completed journal guard'
        if re.fullmatch(WID+r'\.pending',n):return 'unsettled author journal: backup refuses while active'
    if top in ('export-staging','ugoira') and re.fullmatch(H32+r'-[1-9][0-9]*\.io-error\.json',n):
        return 'job I/O failure diagnostic, not a portable record'
    if top=='external-vault' and (n in ('CURRENT','EXTERNAL_VAULT_V1','settings.json')
            or n.endswith(('.enc','.dpapi','.salt'))): return 'vault identity, ciphertext or account settings'
    if top=='image-cache' and (n=='.pixivvault-thumbnail-cache' or re.fullmatch(H64+r'\.cache',n)):
        return 'replaceable thumbnail and its cache identity'
    if top=='similarity-index' and n in ('.pixivvault-egara-index-v1','embeddings.sqlite3'):
        return 'derived embeddings and their index identity'
    if top=='legacy-library-copies' and n.endswith(('.db','.sqlite3')): return 'separately preserved legacy read-only database'
    if top in ('export-staging','legacy-zip-exports') and '.incomplete' in parts: return 'uncommitted output staging'
    if top=='export-staging' and parts[1:3]==['projection','.bodies'] and (
            (len(parts)==5 and re.fullmatch(H64,parts[3]) and re.fullmatch(r'[0-9]+',n)) or
            (len(parts)==5 and re.fullmatch(r'(?:novel|ugoira)-'+WID,parts[3]) and re.fullmatch(H64,n)) or
            (len(parts)==4 and re.fullmatch(H64,n))):
        return 'separately kept projection body (content-addressed; may be hard-linked)'
    if top=='export-staging' and 'projection' in parts and n=='ugoira_meta.json': return 'separately preserved frame export metadata'
    if n in ('.pixivvault-native-storage.json','.pixivvault-profile-stop-binding.v1') or 'network-stop' in n or 'user-stop' in n:
        return 'environment identity or STOP'
    if n.endswith(('-wal','-shm','-journal','.lock','.tmp','.prepared')) or n in ('.owner', '.owner.lock'):
        return 'transient owner or SQLite sidecar'
    if n in ('bookmark-cache.sqlite3','legacy-capacity.sqlite3','d2-derived-tags-v1.sqlite3') or 'verify-cache' in n:
        return 'rebuildable cache'
    if any(x.startswith('visual-preference-') for x in parts): return 'environment-bound derived preferences'
    if n.endswith(('.png','.jpg','.jpeg','.webp','.gif','.mp4','.zip','.epub','.txt')): return 'separately kept media'
    if any(x in ('incomplete','generation-incomplete','gif-incomplete','mp4-incomplete','codec-incomplete','.staging','diagnostics') for x in parts):
        return 'transient staging or diagnostics'
    if any(x in ('legacy-quarantine','legacy-ledger') for x in parts): return 'path-bound legacy data'
    if n in ('learning-reset-backup.sqlite3','learning-reset-backup.pending.sqlite3'): return 'a previous reset snapshot, not the live learning database'
    if n in ('pixiv-follow-response-log.jsonl','pixiv-comm-failure-log.jsonl'): return 'transient response log'
    return None
