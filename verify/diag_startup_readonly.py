"""Inspect an explicit Native profile with the product's read-only media readers."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit


def _deny_mutation(event, args):
    if event == 'open' and args[2] & (
            os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
        raise PermissionError('diagnostic write denied')
    if event == 'sqlite3.connect':
        target = str(args[0])
        query = parse_qs(urlsplit(target).query)
        if not target.startswith('file:') or query != {'mode': ['ro'], 'immutable': ['1']}:
            raise PermissionError('diagnostic requires immutable read-only SQLite')
    if event in {
        'os.mkdir', 'os.remove', 'os.rmdir', 'os.rename', 'os.link', 'os.symlink', 'os.truncate',
        'os.chmod', 'os.chown', 'os.utime', 'os.startfile', 'os.system', 'os.exec', 'os.spawn',
        'subprocess.Popen', 'socket.connect', 'socket.sendto', 'socket.getaddrinfo',
        'socket.gethostbyname', 'socket.gethostbyaddr', 'sqlite3.load_extension',
    }:
        raise PermissionError('diagnostic side effect denied')


def _scope_for_existing_bindings(root):
    from pixivvault_nicegui.managed_network_stop_gate import _file_identity
    from pixivvault_nicegui.managed_network_stop_profile_scope import (
        ManagedProfileNetworkStopScope, _GATE_NAME, _require_stop_scope,
    )
    from pixivvault_nicegui.managed_network_stop_shared_scope import (
        _GATE_FILE, _OWNER_FILE, _file_identity_directory, _file_pair,
        _readonly_owner_json, shared_owner_root,
    )
    from pixivvault_nicegui.native_profile import PROFILE_DB

    # Only the data needed by the existing storage binding verifier. Opening
    # the executable STOP scope would acquire writer resources.
    scope = object.__new__(ManagedProfileNetworkStopScope)
    scope.root = root
    scope.profile_identity = _file_identity(root / PROFILE_DB)
    _require_stop_scope(root, scope.profile_identity)
    scope.gate = SimpleNamespace(_database_identity=_file_identity(root / _GATE_NAME))
    scope.shared_owner = None
    # An older destination can be bound by the product's verified migration
    # archive. Check the sealed owner identities without constructing its gate.
    shared = shared_owner_root() if sys.platform == 'win32' else None
    if shared is not None:
        def check_owner():
            seal = _readonly_owner_json(shared / _OWNER_FILE)
            if (_file_pair(seal['root_identity']) != _file_identity_directory(shared)
                    or _file_pair(seal['gate_identity']) != _file_identity(shared / _GATE_FILE)
                    or _file_pair(seal['lock_identity']) != _file_identity(shared / (_GATE_FILE + '.lock'))):
                raise ValueError('shared identity changed')

        scope.shared_owner = SimpleNamespace(root=shared, _check_owner=check_owner)
    return scope


def _verify_artworks(parent, scope):
    from pixivvault_nicegui.fs_paths import native_io_path
    from pixivvault_nicegui.native_profile import ROOT_NAMES, STORAGE_FOLDER
    from pixivvault_nicegui.native_saved_artworks import _RetainedArtworks

    try:
        native_io_path(parent / STORAGE_FOLDER / ROOT_NAMES['pixiv_download_root']).lstat()
    except FileNotFoundError:
        return Counter(absent=1)
    owner = _RetainedArtworks(parent, scope)
    snapshot, _, _ = owner.catalog_snapshot_priority(priority_limit=2**31, discover_archives=False)
    owner.assert_owned()
    if owner._generations.state_snapshot(recover=False)['revision'] != snapshot.revision:
        return Counter(changed=1)
    return Counter(verified=len(snapshot.receipts), damaged=len(snapshot.unreadable))


def _verify_secondary(parent, locations, library_type, kind):
    from pixivvault_nicegui.native_profile import ROOT_NAMES, STORAGE_FOLDER
    from pixivvault_nicegui.fs_paths import native_io_path

    try:
        native_io_path(parent / STORAGE_FOLDER / ROOT_NAMES[kind]).lstat()
    except FileNotFoundError:
        return Counter(absent=1)
    library = library_type(locations)
    library._verify_startup_root(parent, lambda: False)
    if library.startup_failures or library.startup_unavailable:
        return Counter(unconfirmed=1)
    verified = library._verified.get(parent)
    if verified is None:
        return Counter(changed=1)
    return Counter(verified=len(verified[1]), damaged=getattr(library, 'startup_damaged', 0))


def inspect_profile(root):
    from pixivvault_nicegui.managed_network_stop_gate import _file_identity
    from pixivvault_nicegui.native_profile import NativeProfileStore, PROFILE_DB
    from pixivvault_nicegui.native_save_drain import SaveDrain
    from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks, assert_native_saved_parent
    from pixivvault_nicegui.native_saved_novels import RetainedNovelLibrary
    from pixivvault_nicegui.native_saved_ugoira import RetainedUgoiraLibrary

    profile_identity = _file_identity(root / PROFILE_DB)
    snapshot = NativeProfileStore.peek(root)
    scope = _scope_for_existing_bindings(root)
    locations = NativeSavedArtworks(snapshot.save_parent, snapshot.previous_save_parents, profile_scope=scope)
    draining = SaveDrain.decode(snapshot.save_drain, snapshot).parent if snapshot.save_drain is not None else None
    counts = {'profile_checked': 1}
    for source, roots in (('active', (snapshot.save_parent,) if snapshot.save_parent is not None else ()),
                          ('previous', snapshot.previous_save_parents)):
        summary = Counter(roots=len(roots))
        for parent in roots:
            if parent == draining:
                summary['handoff_pending'] += 1
                continue
            if parent.drive.startswith('\\\\'):
                summary['remote_path_unchecked'] += 1
                continue
            try:
                assert_native_saved_parent(parent, scope)
            except Exception:
                summary['root_unavailable' if source == 'previous' else 'root_unconfirmed'] += 1
                continue
            checks = {
                'image': lambda: _verify_artworks(parent, scope),
                'novel': lambda: _verify_secondary(parent, locations, RetainedNovelLibrary, 'novel_download_root'),
                'ugoira': lambda: _verify_secondary(parent, locations, RetainedUgoiraLibrary, 'ugoira_root'),
            }
            for kind, check in checks.items():
                try:
                    outcome = check()
                except Exception as error:
                    timeout = isinstance(error, TimeoutError) or getattr(error, 'verification_timeout', False)
                    permission = isinstance(error, PermissionError) or getattr(error, 'verification_permission', False)
                    outcome = Counter(timeout=1) if timeout else Counter(permission=1) if permission else Counter(unconfirmed=1)
                for key, count in outcome.items():
                    summary[f'{kind}_{key}'] += count
        counts[source] = dict(summary)
    if _file_identity(root / PROFILE_DB) != profile_identity or NativeProfileStore.peek(root) != snapshot:
        return {'profile_changed': 1}
    return counts


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(_deny_mutation)
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument('profile', nargs='?')
    try:
        args, extra = parser.parse_known_args()
        if args.profile is None or extra:
            raise ValueError('invalid diagnostic arguments')
        root = Path(args.profile)
        if not root.is_absolute() or '..' in root.parts or root.drive.startswith('\\\\'):
            raise ValueError('explicit local absolute profile required')
    except (ValueError, argparse.ArgumentError):
        print('{"invalid_arguments": 1}')
        return 2
    # Allow running from this checkout with the supplied read-only venv.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    try:
        result = inspect_profile(root)
    except (KeyboardInterrupt, TimeoutError):
        result = {'interrupted_or_timed_out': 1}
    except Exception:
        result = {'profile_or_binding_unconfirmed': 1}
    print(json.dumps(result, sort_keys=True))
    return 0 if 'profile_checked' in result else 1


if __name__ == '__main__':
    raise SystemExit(main())
