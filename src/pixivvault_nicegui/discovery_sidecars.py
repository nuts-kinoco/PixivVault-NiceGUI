"""Registered local stores co-located with managed discovery, not learning files."""
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
from threading import Lock

from .fs_paths import sqlite_readonly_uri


def require_main_bootstrap(connection: sqlite3.Connection) -> None:
    """A new store commits identity directly to the main SQLite file.

    Read the local mode before creation. Never change the mode of this or
    another connection, and never apply this check to an existing store.
    """
    if connection.execute('PRAGMA journal_mode').fetchone() != ('delete',):
        raise ValueError('new discovery sidecar requires rollback-journal mode')


@dataclass(frozen=True)
class DiscoverySidecar:
    directory: str
    database: str
    identity_table: str
    identity: str
    payload_tables: tuple[str, ...]
    # Immutable readers cannot see SQLite's writer lock during first creation.
    bootstrap_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    def validate(self, directory: Path) -> None:
        """Recognize existing stores without adopting, initializing, or editing them."""
        with self.bootstrap_lock:
            database = self._checked_database(directory)
            try:
                with closing(sqlite3.connect(sqlite_readonly_uri(database, immutable=True), uri=True)) as conn:
                    tables = {name for name, in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                    if (self.identity_table not in tables
                            or not set(self.payload_tables) <= tables
                            or conn.execute(f'SELECT kind FROM {self.identity_table} LIMIT 2').fetchall()
                            != [(self.identity,)]):
                        raise ValueError('discovery sidecar identity or schema mismatch')
            except sqlite3.DatabaseError as exc:
                raise ValueError('invalid discovery sidecar database') from exc

    def _checked_database(self, directory: Path) -> Path:
        from .managed_downloads import _safe_path

        _safe_path(directory)
        database = directory / self.database
        names = {self.database, *(self.database + suffix for suffix in ('-journal', '-wal', '-shm'))}
        for entry in directory.iterdir():
            if entry.name not in names:
                raise ValueError('discovery sidecar contains an unmanaged file')
            _safe_path(entry, file=True)
        # The two writers require rollback-journal mode before creating the
        # identity and mandatory tables, all in one transaction. Identity does
        # not change after bootstrap. Never touch source journal/WAL/SHM here.
        # A foreign WAL-only bootstrap is not treated as a verified store.
        _safe_path(database, file=True)
        return database


UNREAD = DiscoverySidecar('d2-new-unread', 'd2-new-unread-v1.sqlite3',
                          'unread_identity', 'pixivvault-d2-unread-v1', ('baselines', 'seen'))
DERIVED_TAGS = DiscoverySidecar('d2-tag-backfill', 'd2-derived-tags-v1.sqlite3',
                                'derived_identity', 'pixivvault-d2-derived-tags-v1', ('predictions',))
BY_DIRECTORY = {spec.directory: spec for spec in (UNREAD, DERIVED_TAGS)}
