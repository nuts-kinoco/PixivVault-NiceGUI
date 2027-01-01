"""Guard acquisition boundaries, including new paths in the same modules.

A deliberately bounded AST check, not proof for dynamically selected transports.
Real gate tests in test_dots_rev2_stop cover runtime refusal and publication.
"""
import ast
from pathlib import Path

import pytest


MODULES = ('batch_engine', 'author_media', 'discovery_engine', 'discovery_learning',
           'learning_prefetch', 'managed_novel_jobs', 'ugoira_practical', 'managed_downloads', 'remote_media', 'ui/learning_view')
CALLS = {'_download_revision', 'verified_author_account', 'list_author', 'list_bookmarks',
         'enqueue', 'get_with_variant', '_get_uncached', '_prefetch_thumbnail',
         'prepare_artwork', 'get_next_batch', 'read_display_image', 'read_download_image',
         'fetch_candidates', 'initialize_once', 'save_explicit_work', 'get_image_bytes',
         'get_artwork_pages', 'get_artwork_original_pages', 'get_ugoira_archive',
         'get_ugoira_manifest', 'get_artwork_update_revision', 'verify_identity',
         'require_identity', 'get_author_artworks_complete', 'get_artwork_download_record'}
HANDLERS = {'_check_stop', '_propagate_stop', 'propagate_stop', '_propagate_image_stop',
            '_remember_stop'}
CLASSIFIERS = {'stop_code', 'job_failure_code'}
CATCHES = {'Exception', 'BaseException', 'PixivReadError', 'HTTPStatusRejected',
           'RemoteRateStopped', 'RuntimeError', 'ManagedNetworkStopped', 'ManagedNetworkGateStorageError',
           'ManagedNetworkGateBusy'}


def _names(handler):
    return {'BaseException'} if handler.type is None else {
        item.id if isinstance(item, ast.Name) else item.attr
        for item in ast.walk(handler.type) if isinstance(item, (ast.Name, ast.Attribute))
    }


def _nodes(nodes):
    """Look at the closest handler first; each nested try is checked separately."""
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Try)):
            continue
        yield node
        yield from _nodes(ast.iter_child_nodes(node))


def _calls(nodes):
    return (n for n in _nodes(nodes) if isinstance(n, ast.Call))


def _for_error(call, handler, names):
    return (isinstance(call, ast.Call) and ast.unparse(call.func).split('.')[-1] in names
            and call.args and isinstance(call.args[0], ast.Name) and call.args[0].id == handler.name)


def _guarded(handler):
    if isinstance(handler.body[-1], ast.Raise) and handler.body[-1].exc is None:
        if not any(isinstance(n, (ast.Return, ast.Continue, ast.Break)) for n in ast.walk(handler)):
            return True
    # Classifiers alone do not propagate. Count them only when the result
    # reaches a typed failure or the prefetcher's terminal-stop record.
    classified = set()
    for node in _nodes(handler.body):
        if _for_error(node, handler, HANDLERS):
            return True
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                if _for_error(node.value, handler, CLASSIFIERS):
                    classified.add(target.id)
                else:
                    classified.discard(target.id)
            if (isinstance(target, ast.Attribute) and target.attr == 'terminal_stop'
                    and isinstance(node.value, ast.Call) and node.value.args
                    and isinstance(node.value.args[0], ast.Name) and node.value.args[0].id in classified):
                return True
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            for arg in node.exc.keywords:
                if arg.arg == 'reason_code' and (_for_error(arg.value, handler, CLASSIFIERS)
                        or (isinstance(arg.value, ast.Name) and arg.value.id in classified)):
                    return True
    return False


def leaks(source):
    for attempt in ast.walk(ast.parse(source)):
        if not isinstance(attempt, ast.Try):
            continue
        protected = {ast.unparse(c.func) for c in _calls(attempt.body)}
        if not any(name.split('.')[-1] in CALLS or name.startswith(('client.get_', 'reader.get_',
                'self.client.get_', 'self.reader.get_', 'self._reader.get_', 'client.search_', 'reader.search_'))
                or name in ('worker.run', 'preflight', 'target', 'self.pin.get', 'self.port.require_allowed')
                for name in protected):
            continue
        for handler in attempt.handlers:
            names = _names(handler)
            if 'DiscoveryAcquisitionStopped' in names and _guarded(handler):
                # _Reader converts gate refusals to this sentinel before source fallback.
                break
            if names & CATCHES and not _guarded(handler):
                yield handler.lineno


@pytest.mark.parametrize('module', MODULES)
def test_no_new_unprotected_acquisition_fallback(module):
    root = Path(__file__).resolve().parents[1] / 'src' / 'pixivvault_nicegui'
    lines = list(leaks((root / f'{module}.py').read_text(encoding='utf-8')))
    assert not lines, (module, lines)


@pytest.mark.parametrize('bad', ('except Exception: return None',
                                 'except BaseException: pass',
                                 'except ManagedNetworkGateBusy: return None',
                                 'except ManagedNetworkGateStorageError: return None',
                                 'except Exception as e:\n        stop_code(e)\n        return None',
                                 'except Exception as e:\n        code = job_failure_code(e)\n        return None',
                                 'except RuntimeError: pass',
                                 'except: raise RuntimeError()',
                                 'except (ValueError, HTTPStatusRejected): return []'))
def test_new_swallowed_stop_is_detected(bad):
    assert list(leaks('def new(reader):\n    try: reader.get_new_source()\n    ' + bad)) == [3]


@pytest.mark.parametrize('ok', ('except ManagedNetworkGateBusy:\n        raise',
                                'except Exception as e:\n        propagate_stop(e)\n        return None'))
def test_valid_stop_propagation_is_not_flagged(ok):
    assert not list(leaks('def new(reader):\n    try: reader.get_new_source()\n    ' + ok))
