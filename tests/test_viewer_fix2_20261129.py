from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from threading import Event
from types import SimpleNamespace as NS

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.ui.pixiv_action_buttons import PixivActionButtons

from test_original_author_follow import action_stack
from z_learning_support_20261118 import open_discovery_view


@pytest.mark.parametrize('invalidate', ['disable', 'close', 'account'])
async def test_learning_bookmark_invalidated_during_verification(tmp_path, monkeypatch, invalidate):
    started = asyncio.Event()
    proceed = asyncio.Event()
    sent = []

    async def verify_account(*, cancelled):
        started.set()
        await proceed.wait()
        return '7'

    async def execute(intent, *, cancelled, **kwargs):
        if cancelled():
            return NS(status='cancelled', remote_state=None)
        sent.append(intent.action)
        return NS(status='confirmed', remote_state=True)

    view, services, _, cleanup = await open_discovery_view(
        tmp_path, monkeypatch, route='/_fix2_learning_bookmark')
    actions = NS(cached_verified_account_id=None, verify_account=verify_account, execute=execute)
    services.pixiv_actions = actions
    try:
        view._on_loaded(NS(args=view._image_url))
        task = asyncio.create_task(view._bookmark_current(dict(
            work_id=view.state.current_artwork.work_id, generation=view.state.generation)))
        await asyncio.wait_for(started.wait(), 2)
        actions.cached_verified_account_id = '9' if invalidate == 'account' else '7'
        if invalidate == 'disable':
            services.pixiv_actions = None
        elif invalidate == 'close':
            view.close()
        proceed.set()
        assert await task is False
        assert sent == []
    finally:
        proceed.set()
        await cleanup()


def _backup_sql_references(tree, relative):
    # New backup code uses generic names (e.g. target); never exempt them by
    # name alone. Recognize direct, literal calls in the binding block only.
    owners = {
        'learning_service.py': {'_backup_before_reset'},
        'lightweight_backup.py': {'_backup_sqlite_readonly', 'verify_backup_contents'},
    }
    if relative not in owners:
        return {}
    references = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef) or fn.name not in owners[relative]:
            continue
        for block in ast.walk(fn):
            bound = set()
            if isinstance(block, ast.With) and len(block.items) == 1:
                item = block.items[0]
                ctx = item.context_expr
                if (isinstance(item.optional_vars, ast.Name) and isinstance(ctx, ast.Call)
                        and ast.unparse(ctx.func) == 'closing' and len(ctx.args) == 1
                        and isinstance(ctx.args[0], ast.Call) and ast.unparse(ctx.args[0].func) == 'sqlite3.connect'):
                    bound.add(item.optional_vars.id)
            elif not isinstance(block, ast.Try):
                continue
            for stmt in block.body:
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    name = stmt.targets[0].id
                    bound.discard(name)
                    if isinstance(stmt.value, ast.Call) and ast.unparse(stmt.value.func) == 'sqlite3.connect':
                        bound.add(name)
                        continue
                elif not isinstance(stmt, (ast.Expr, ast.If)):
                    break
                for call in ast.walk(stmt.test if isinstance(stmt, ast.If) else stmt):
                    if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                            and call.func.attr == 'execute' and isinstance(call.func.value, ast.Name)
                            and call.func.value.id in bound and not call.keywords and len(call.args) == 1
                            and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)):
                        references[call.func] = (relative, fn.name, call.func.value.id, call.args[0].value)
                if isinstance(stmt, ast.If):
                    break
    return references


def _portable_backup_sql(tree, relative):
    """Only literal read queries on a connection to an immutable staged DB.
    An unbound db.execute, a writer, dynamic SQL or a new query stays visible.
    """
    if relative != 'backup_unit_verify.py':
        return {}
    found = {}
    for fn in tree.body:
        if not isinstance(fn,ast.FunctionDef) or fn.name not in ('jobs','verify'):
            continue
        for block in ast.walk(fn):
            if not isinstance(block,ast.With) or len(block.items)!=1:
                continue
            item = block.items[0]
            ctx = ast.unparse(item.context_expr)
            if not (isinstance(item.optional_vars,ast.Name) and item.optional_vars.id=='db'
                    and ctx in ("closing(sqlite3.connect(sqlite_readonly_uri(root / 'jobs.sqlite3'), uri=True))",
                                "closing(sqlite3.connect(sqlite_readonly_uri(root / 'bindings.sqlite3'), uri=True))")):
                continue
            if any(isinstance(n,ast.Name) and n.id=='db' and isinstance(n.ctx,(ast.Store,ast.Del))
                   for stmt in block.body for n in ast.walk(stmt)):
                continue  # never authorize a receiver rebound inside the block
            for statement in block.body:
                for call in ast.walk(statement):
                    if (isinstance(call,ast.Call) and isinstance(call.func,ast.Attribute)
                            and ast.unparse(call.func)=='db.execute' and len(call.args)==1 and not call.keywords
                            and isinstance(call.args[0],ast.Constant) and isinstance(call.args[0].value,str)):
                        found[call.func]=(fn.name,ctx,call.args[0].value)
    return found


def test_backup_sql_does_not_exempt_unrelated_execute_references():
    tree = ast.parse("""
def _backup_sqlite_readonly():
    try:
        dst = sqlite3.connect(path)
        dst.execute('PRAGMA integrity_check')
        callback = dst.execute
        dst.execute(dynamic)
        dst = other
        dst.execute('PRAGMA integrity_check')
    finally:
        pass
""")
    assert list(_backup_sql_references(tree, 'lightweight_backup.py').values()) == [
        ('lightweight_backup.py', '_backup_sqlite_readonly', 'dst', 'PRAGMA integrity_check')
    ]
    assert not _backup_sql_references(tree, 'other.py')


def _sidecar_sql_references(tree, relative):
    # Exempt only these read-only SQLite calls, not other uses of execute.
    if relative != 'discovery_sidecars.py':
        return {}
    expected = {
        ('require_main_bootstrap', "connection.execute('PRAGMA journal_mode')"),
        ('validate', "conn.execute(\"SELECT name FROM sqlite_master WHERE type='table'\")"),
        ('validate', "conn.execute(f'SELECT kind FROM {self.identity_table} LIMIT 2')"),
    }
    found = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef) or fn.name not in {'require_main_bootstrap', 'validate'}:
            continue
        if fn.name == 'require_main_bootstrap':
            if len(fn.args.args) != 1 or ast.unparse(fn.args.args[0]) != 'connection: sqlite3.Connection':
                continue
            scope, name = fn, 'connection'
        else:
            contexts = [block for block in ast.walk(fn) if isinstance(block, ast.With)
                        and len(block.items) == 1
                        and ast.unparse(block.items[0].context_expr) ==
                        'closing(sqlite3.connect(sqlite_readonly_uri(database, immutable=True), uri=True))'
                        and ast.unparse(block.items[0].optional_vars) == 'conn']
            if len(contexts) != 1:
                continue
            scope, name = contexts[0], 'conn'
        if any(isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Store)
               for stmt in scope.body for node in ast.walk(stmt)):
            continue
        for node in ast.walk(scope):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            key = (fn.name, ast.unparse(node))
            if key in expected:
                found[node.func] = key
    return found


def test_sidecar_sql_exempts_only_direct_read_calls_in_the_owned_connection():
    source = """
def validate(self, database):
    with closing(sqlite3.connect(sqlite_readonly_uri(database, immutable=True), uri=True)) as conn:
        conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        callback = conn.execute
        conn.execute('DELETE FROM unrelated')
"""
    tree = ast.parse(source)
    allowed = _sidecar_sql_references(tree, 'discovery_sidecars.py')
    references = [node for node in ast.walk(tree)
                  if isinstance(node, ast.Attribute) and node.attr == 'execute']
    assert len(allowed) == 1
    assert len([node for node in references if node not in allowed]) == 2
    reassigned = ast.parse(source.replace("        callback = conn.execute", "        conn = other\n        callback = conn.execute"))
    assert not _sidecar_sql_references(reassigned, 'discovery_sidecars.py')
    assert not _sidecar_sql_references(tree, 'other.py')


def _retained_queue_sql(tree, relative):
    """Identify the single history read on the in-memory portable queue copy."""
    found = {}
    if relative != 'job_service.py':
        return found
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name != 'portable_retained_queue':
            continue
        for block in fn.body:
            if not isinstance(block, ast.With) or len(block.items) != 1:
                continue
            item = block.items[0]
            if not (isinstance(item.optional_vars, ast.Name) and item.optional_vars.id == 'target'
                    and ast.unparse(item.context_expr) == "closing(sqlite3.connect(':memory:'))"):
                continue
            if any(isinstance(n, ast.Name) and n.id == 'target' and isinstance(n.ctx, (ast.Store, ast.Del))
                   for stmt in block.body for n in ast.walk(stmt)):
                continue
            # Only the direct iteration source, never a nested function or captured callback.
            for stmt in block.body:
                if not isinstance(stmt, ast.Assign) or not isinstance(stmt.value, ast.ListComp):
                    continue
                call = stmt.value.generators[0].iter
                if isinstance(call, ast.Call) and ast.unparse(call) == "target.execute('SELECT job_id FROM job_history')":
                    found[call.func] = (relative, fn.name, call.func.value.id, call.args[0].value)
    return found


@pytest.mark.parametrize('variant', [
    'owned', 'other-file', 'other-function', 'other-db', 'rebound', 'other-query',
    'dynamic-query', 'callback', 'additional-callback', 'duplicate',
])
def test_retained_queue_sql_guard_is_exact(variant):
    call = "target.execute('SELECT job_id FROM job_history')"
    line = f"        invalid = [jid for jid, in {call} if jid not in history]\n"
    body = line
    if variant == 'rebound':
        body = '        target = other\n' + line
    elif variant in ('other-query', 'dynamic-query'):
        body = line.replace(call, "target.execute('SELECT 1')" if variant == 'other-query' else 'target.execute(query)')
    elif variant == 'callback':
        body = '        callback = target.execute\n'
    elif variant == 'additional-callback':
        body += '        callback = target.execute\n'
    elif variant == 'duplicate':
        body += line
    owner = 'other' if variant == 'other-function' else 'portable_retained_queue'
    db = 'file.db' if variant == 'other-db' else ':memory:'
    tree = ast.parse(f"def {owner}():\n    with closing(sqlite3.connect({db!r})) as target:\n" + body)
    allowed = _retained_queue_sql(tree, 'other.py' if variant == 'other-file' else 'job_service.py')
    refs = {n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == 'execute'}
    # Same two conditions as the real gate: one identified read, no unexpected raw call.
    assert (len(allowed) == 1 and not refs.difference(allowed)) == (variant == 'owned')


def test_only_shared_action_request_can_call_pixiv_execute():
    root = Path(__file__).resolve().parents[1] / 'src' / 'pixivvault_nicegui'
    # SQL receivers are allowed only in their current owners. Match the other
    # references exactly, including methods taken as callbacks before invocation.
    sql = {
        'author_media.py': 'db', 'batch_runs.py': 'c connection self._connection',
        'bookmark_cache_store.py': 'self._db', 'browser_cookie_source.py': 'connection',
        'capacity_cache.py': 'db self._db', 'derived_tags.py': 'self._conn', 'discovery_engine.py': 'db.conn',
        'discovery_learning.py': 'conn db.conn', 'discovery_seed.py': 'conn db.conn target.conn',
        'discovery_settings.py': 'conn', 'duplicate_inspection.py': 'conn',
        'extension_application.py': 'db', 'extension_cookie_store.py': 'connection db',
        'failed_records_repository.py': 'conn', 'failed_record_dismissals.py': 'conn self._conn',
        'following_sync.py': 'connection self._connection', 'job_service.py': 'connection self.connection',
        'learning_repository.py': 'self.db.conn', 'learning_service.py': 'connection db.conn',
        'legacy_author_sync.py': 'conn', 'legacy_ledger_rebuild.py': 'conn',
        'legacy_library_copies.py': 'checked connection destination marked origin',
        'legacy_metadata_export.py': 'dest src', 'legacy_similarity_inputs.py': 'db',
        'library_repository.py': 'self._conn', 'managed_network_stop_gate.py': 'conn',
        'managed_network_stop_history_readonly.py': 'conn', 'managed_scheduler.py': 'self._db',
        'managed_similarity.py': 'connection self._conn', 'managed_stop_migration.py': 'c con',
        'metadata_ledger.py': 'self._db', 'native_profile.py': 'connection self._connection',
        'native_queue_handoff.py': 'connection store.connection',
        'native_save_drain.py': 'connection', 'native_saved_novels.py': 'db_conn', 'native_saved_ugoira.py': 'conn',
        'preferences.py': 'self._conn', 'recommendation_state.py': 'conn self.db',
        'services.py': 'conn', 'similar_saved.py': 'connection', 'unread_ledger.py': 'self._conn',
        'visual_preference_store.py': 'db',
        'legacy/database.py': 'conn self.conn',
    }
    expected = {
        'execute': {
            'duplicate_inspection.py': 'self.legacy self.owner.quarantine',
            'legacy_quarantine.py': 'self._physical', 'pixiv_actions.py': 'self._writer',
            'pixiv_read_client.py': 'policy', 'ui/duplicate_view.py': 'self.source self.source',
            'ui/learning_reset.py': 'self', 'ui/stop_migration_view.py': 'self self.service',
            'ui/pixiv_action_request.py': 'self.actions',
        },
        'reconcile': {
            'author_media.py': 'self self', 'batch_engine.py': 'media',
            'managed_novel_jobs.py': 'self.store self.store self.store', 'managed_scheduler.py': 'self self self self',
            # Both calls reconcile local author admissions and verified receipts.
            'managed_ugoira.py': 'self.frames', 'services.py': 'self.author_media self.author_media',
            'native_saved_novels.py': 'NovelExportStore self.store owner.store',
            'ui/pixiv_action_request.py': 'self.actions',
        },
        'reconcile_from_reader': {'pixiv_actions.py': 'self._writer'},
    }
    portable_calls = []
    backup_calls = []
    sidecar_calls = []
    ai_sql_calls = []
    raw_calls = []
    for path in root.rglob('*.py'):
        relative = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_bytes(), filename=str(path))
        backup_sql = _backup_sql_references(tree, relative)
        backup_sql.update(_retained_queue_sql(tree, relative))
        portable_sql = _portable_backup_sql(tree, relative)
        sidecar_sql = _sidecar_sql_references(tree, relative)
        ai_sql = {node.func: ast.unparse(node) for node in ast.walk(tree)
                  if relative == 'saved_ai_metadata.py' and isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Attribute) and node.func.attr == 'execute'
                  and ast.unparse(node.func.value) == 'db'}
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in expected:
                if node in portable_sql:
                    portable_calls.append(portable_sql[node]); continue
                if node in ai_sql:
                    ai_sql_calls.append(ai_sql[node])
                    continue
                if node in sidecar_sql:
                    sidecar_calls.append(sidecar_sql[node])
                    continue
                if node in backup_sql:
                    backup_calls.append(backup_sql[node])
                    continue
                receiver = ast.unparse(node.value)
                if node.attr == 'execute' and receiver in sql.get(relative, '').split():
                    continue
                raw_calls.append((node.attr, relative, receiver))
    read_jobs = "closing(sqlite3.connect(sqlite_readonly_uri(root / 'jobs.sqlite3'), uri=True))"
    read_bindings = "closing(sqlite3.connect(sqlite_readonly_uri(root / 'bindings.sqlite3'), uri=True))"
    assert sorted(portable_calls)==sorted([
        ('verify',read_bindings,'PRAGMA application_id'), ('verify',read_bindings,'SELECT parent,key,job FROM children LIMIT 0')])
    # The old direct SQL queries are gone. The staged read-only JobService DB
    # now uses the same validated schema/decoder as its owner. This is not a
    # module-wide allowance for execute() or for another path/receiver.
    verifier=ast.parse((root/'backup_unit_verify.py').read_text('utf8'))
    jf=next(f for f in verifier.body if isinstance(f,ast.FunctionDef) and f.name=='job_sets')
    block=next(b for b in ast.walk(jf) if isinstance(b,ast.With))
    assert len(block.items)==1 and ast.unparse(block.items[0].context_expr)==read_jobs
    assert ast.unparse(block.items[0].optional_vars)=='db'
    assert [ast.unparse(l) for l in block.body]==['verify_job_schema(db)','return read_job_records(db)']
    reset = ('learning_service.py', '_backup_before_reset')
    copy = ('lightweight_backup.py', '_backup_sqlite_readonly')
    verify = ('lightweight_backup.py', 'verify_backup_contents')
    assert sorted(backup_calls) == sorted([
        (*reset, 'old', 'SELECT id, payload FROM learning_service_identity'),
        (*reset, 'target', 'PRAGMA journal_mode=DELETE'),
        (*reset, 'target', 'PRAGMA integrity_check'),
        (*copy, 'src', 'PRAGMA query_only=ON'),
        (*copy, 'src', 'PRAGMA busy_timeout=5000'),
        (*copy, 'dst', 'PRAGMA busy_timeout=5000'),
        (*copy, 'dst', 'PRAGMA journal_mode=DELETE'),
        (*copy, 'dst', 'PRAGMA integrity_check'),
        (*verify, 'conn', 'PRAGMA query_only=ON'),
        (*verify, 'conn', 'PRAGMA integrity_check'),
        ('job_service.py', 'portable_retained_queue', 'target', 'SELECT job_id FROM job_history'),
    ])
    assert sorted(sidecar_calls) == sorted([
        ('require_main_bootstrap', "connection.execute('PRAGMA journal_mode')"),
        ('validate', "conn.execute(\"SELECT name FROM sqlite_master WHERE type='table'\")"),
        ('validate', "conn.execute(f'SELECT kind FROM {self.identity_table} LIMIT 2')"),
    ])
    # The database is opened read-only; enumerate each permitted statement.
    assert sorted(ai_sql_calls) == sorted([
        "db.execute('PRAGMA query_only=ON')",
        "db.execute('PRAGMA user_version')",
        "db.execute(\"SELECT json_body,json_sha FROM metadata WHERE work_id=? AND base_sha=? AND state='done' AND length(json_body)<=?\", (wid, digest, MAX_METADATA_BYTES))",
    ])
    assert sorted(raw_calls) == sorted((method, path, receiver)
        for method, owners in expected.items() for path, receivers in owners.items()
        for receiver in receivers.split())


@pytest.mark.parametrize('invalidate', ['disable', 're-enable', 'close'])
async def test_follow_guard_runs_at_actual_pre_post_checkpoint(action_stack, monkeypatch, invalidate):
    stack = action_stack
    services = NS(pixiv_actions=stack.actions, pixiv_actions_revision=1, live_client=stack.reader)
    reached_dispatch = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    mark_dispatch = stack.actions._mark_dispatch

    def wait_at_dispatch(control):
        loop.call_soon_threadsafe(reached_dispatch.set)
        assert release.wait(5)
        return mark_dispatch(control)

    monkeypatch.setattr(stack.actions, '_mark_dispatch', wait_at_dispatch)
    client = Client(ui.page('/_fix2_before_post'))
    task = None
    try:
        with client:
            button = PixivActionButtons(services)
            button.bind('11', '91')
            task = asyncio.create_task(button.click('follow', button.follow.props['data-action-token']))
            await asyncio.wait_for(reached_dispatch.wait(), 3)
            if invalidate == 'close':
                button.close()
            else:
                services.pixiv_actions = None
                services.pixiv_actions_revision += 1
                if invalidate == 're-enable':
                    services.pixiv_actions = stack.actions
                    services.pixiv_actions_revision += 1
            release.set()
            assert await task is False
            assert stack.http.posts == []
    finally:
        release.set()
        if task is not None:
            await task
        client.delete()
