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


def _verify_ugoira(parent, locations):
    from pixivvault_nicegui.native_profile import ROOT_NAMES, STORAGE_FOLDER
    from pixivvault_nicegui.fs_paths import native_io_path
    from pixivvault_nicegui.native_saved_ugoira import RetainedUgoiraLibrary

    try:
        native_io_path(parent / STORAGE_FOLDER / ROOT_NAMES['ugoira_root']).lstat()
    except FileNotFoundError:
        return Counter(absent=1)
    library = RetainedUgoiraLibrary(locations)
    library._verify_startup_root(parent, lambda: False)
    if library.startup_failures or library.startup_unavailable:
        return Counter(unconfirmed=1)
    verified = library._verified.get(parent)
    if verified is None:
        return Counter(changed=1)
    return Counter(verified=len(verified[1]), damaged=getattr(library, 'startup_damaged', 0))


def inspect_profile(root):
    from pixivvault_nicegui.fs_paths import path_entry_exists
    from pixivvault_nicegui.managed_network_stop_gate import _file_identity
    from pixivvault_nicegui.native_profile import NativeProfileStore, PROFILE_DB, ROOT_NAMES, STORAGE_FOLDER, _assert_chain
    from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
    from pixivvault_nicegui.native_save_drain import SaveDrain
    from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks, assert_native_saved_parent
    from pixivvault_nicegui.native_saved_novels import RetainedNovelLibrary

    profile_identity = _file_identity(root / PROFILE_DB)
    snapshot = NativeProfileStore.peek(root)
    scope = _scope_for_existing_bindings(root)
    locations = NativeSavedArtworks(snapshot.save_parent, snapshot.previous_save_parents, profile_scope=scope)
    novels = RetainedNovelLibrary(locations)
    draining = SaveDrain.decode(snapshot.save_drain, snapshot).parent if snapshot.save_drain is not None else None
    counts = {'profile_checked': 1}
    active_image_unknown = active_ugoira_unknown = stop_check_required = False
    for source, roots in (('active', (snapshot.save_parent,) if snapshot.save_parent is not None else ()),
                          ('previous', snapshot.previous_save_parents)):
        summary = Counter(roots=len(roots))
        for parent in roots:
            if parent == draining:
                summary['handoff_pending'] += 1
                continue
            if parent.drive.startswith('\\\\'):
                summary['remote_path_unchecked'] += 1
                active_image_unknown |= source == 'active'
                continue
            try:
                assert_native_saved_parent(parent, scope)
            except Exception:
                summary['root_unavailable' if source == 'previous' else 'root_unconfirmed'] += 1
                active_image_unknown |= source == 'active'
                continue
            if source == 'active' and snapshot.cookie_file is not None:
                novel_root = parent / STORAGE_FOLDER / ROOT_NAMES['novel_download_root']
                try:
                    _assert_chain(novel_root)
                    stop_check_required = any(path_entry_exists(
                        novel_root / ('.pixivvault-network-stop.sqlite3' + suffix))
                        for suffix in ('', '.lock', '-journal', '-wal', '-shm'))
                except (OSError, ValueError):
                    stop_check_required = True
                if stop_check_required:
                    summary['novel_stop_check_required'] += 1
            checks = {
                'image': lambda: _verify_artworks(parent, scope),
                'novel': lambda: novels._verify_startup_root(parent, lambda: False),
                'ugoira': lambda: _verify_ugoira(parent, locations),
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
                if source == 'active' and outcome.keys() - {'verified', 'damaged', 'absent'}:
                    active_image_unknown |= kind == 'image'
                    active_ugoira_unknown |= kind == 'ugoira'
        counts[source] = dict(summary)
    if _file_identity(root / PROFILE_DB) != profile_identity or NativeProfileStore.peek(root) != snapshot:
        return {'profile_changed': 1, 'settings_editable': False}
    startup = NativeMediaStartup()
    startup.ready = startup.background_done = True
    startup.failed = active_image_unknown or stop_check_required
    startup.media_verification.finish_initialization()
    observed = SimpleNamespace(closing=False, media_startup=startup, _retained_novels=novels,
                               _retained_ugoira=SimpleNamespace(startup_failures=int(active_ugoira_unknown)))
    counts['settings_editable'] = startup.settings_generation(observed) is not None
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
        print('{"invalid_arguments": 1, "settings_editable": false}')
        return 2
    # Allow running from this checkout with the supplied read-only venv.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    try:
        result = inspect_profile(root)
    except (KeyboardInterrupt, TimeoutError):
        result = {'interrupted_or_timed_out': 1, 'settings_editable': False}
    except Exception:
        result = {'profile_or_binding_unconfirmed': 1, 'settings_editable': False}
    print(json.dumps(result, sort_keys=True))
    return 0 if 'profile_checked' in result else 1


if __name__ == '__main__':
    raise SystemExit(main())
