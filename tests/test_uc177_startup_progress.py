"""Headless regression checks for the Windows startup progress window."""

import atexit
from io import BytesIO
from queue import Queue
import subprocess
import sys
from threading import Thread

import pytest

from pixivvault_nicegui import bootstrap, native_instance, native_layout, native_startup_progress
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from test_first_local_start_20261114 import workspace
from test_stage5_r1_native_first_draft_shared import _stub_native

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows native entry')


@pytest.fixture
def native_launch(tmp_path, monkeypatch):
    from nicegui import app

    calls, recovered, _ = _stub_native(monkeypatch)
    layout = native_layout.fit_startup_window((-1920, 0, 0, 1040), 96)
    monkeypatch.setattr(native_layout, 'current_startup_layout', lambda: layout)
    events, handlers = [], {}
    monkeypatch.setattr(type(app.native), 'on',
                        lambda self, name, callback: handlers.update({name: callback}))

    class Owner:
        def close(self):
            events.append('release')

    def claim(_root):
        events.append('claim')
        return Owner()

    monkeypatch.setattr(native_instance, 'claim_or_restore', claim)
    return (['--native', '--profile-root', str(tmp_path / 'profile')],
            events, handlers, calls, recovered)


def test_progress_starts_after_owner_claim_before_preparation_and_closes_on_shown(
        tmp_path, monkeypatch, native_launch, suppress_native_progress_window):
    from nicegui import ui

    args, events, handlers, _, recovered = native_launch
    pipe = BytesIO()

    def spawn(command, **kwargs):
        events.append('progress')
        assert kwargs['stdin'] == subprocess.PIPE
        left, _, width, _ = map(int, command[-4:])
        assert -1920 <= left < left + width <= 0
        return type('Child', (), {'stdin': pipe, 'wait': lambda self, timeout: 0})()

    def prepare(**_kwargs):
        assert events == ['claim', 'progress']
        assert not pipe.closed
        events.append('prepare')

    def run(**_kwargs):
        assert not pipe.closed
        handlers['shown']()
        assert pipe.closed
        events.append('shown')

    monkeypatch.setattr(subprocess, 'Popen', spawn)
    monkeypatch.setattr(native_startup_progress, '_launch', suppress_native_progress_window)
    monkeypatch.setattr(bootstrap, 'register_pages', prepare)
    monkeypatch.setattr(ui, 'run', run)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(args) == 0
    assert events == ['claim', 'progress', 'prepare', 'shown', 'release']
    assert not recovered


def test_restored_owner_and_check_mode_do_not_spawn(tmp_path, monkeypatch, native_launch):
    args, events, handlers, calls, recovered = native_launch
    monkeypatch.setattr(native_instance, 'claim_or_restore', lambda _root: None)
    monkeypatch.setattr(native_startup_progress, '_launch',
                        lambda *_: pytest.fail('unexpected progress window'))
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main([*args, '--check']) == 0
        assert bootstrap.main(args) == 0
    assert not (events or handlers or calls or recovered)


def test_browser_start_never_spawns(monkeypatch):
    from nicegui import ui

    monkeypatch.setattr(bootstrap, 'register_pages', lambda **_: None)
    monkeypatch.setattr(ui, 'run', lambda **kw: not kw['native'] or pytest.fail('native mode'))
    monkeypatch.setattr(native_startup_progress, '_launch',
                        lambda *_: pytest.fail('unexpected progress window'))
    assert bootstrap.main([]) == 0


def test_spawn_failure_keeps_starting(tmp_path, monkeypatch, native_launch):
    args, events, handlers, calls, recovered = native_launch

    def unavailable(_layout):
        raise OSError('synthetic child creation failure')

    monkeypatch.setattr(native_startup_progress, '_launch', unavailable)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(args) == 0
    assert events == ['claim', 'release'] and len(calls) == 1
    assert not (handlers or recovered)


def test_handled_copy_failure_keeps_progress_until_recovery_window_shown(
        tmp_path, monkeypatch, native_launch):
    from nicegui import ui
    from pixivvault_nicegui.legacy_library_copies import LegacyCopyError

    args, _, handlers, _, recovered = native_launch
    pipe = BytesIO()
    monkeypatch.setattr(native_startup_progress, '_launch',
                        lambda _: type('Child', (), {'stdin': pipe, 'wait': lambda self, timeout: 0})())

    def fail(**_kwargs):
        raise LegacyCopyError('synthetic missing copy')

    def run(**_kwargs):
        assert recovered[0][1] == {'legacy_copy_error': True}
        assert not pipe.closed
        handlers['shown']()

    monkeypatch.setattr(bootstrap, 'register_pages', fail)
    monkeypatch.setattr(ui, 'run', run)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(args) == 0
    assert pipe.closed


@pytest.mark.parametrize(('stage', 'code'), [('shared_stop', b'P'), ('register_pages', b'P'), ('run', b'W')])
def test_startup_failure_sends_only_fixed_reason_before_owner_release(
        tmp_path, monkeypatch, native_launch, stage, code):
    from nicegui import ui
    from pixivvault_nicegui import managed_network_stop_startup

    args, events, _, _, _ = native_launch
    pipe = BytesIO()

    class Child:
        stdin = pipe

        def wait(self, timeout=None):
            assert events == ['claim']
            assert pipe.getvalue() == code
            events.append('reaped')
            return 0

    def fail(*_args, **_kwargs):
        raise OSError('synthetic error details')

    monkeypatch.setattr(native_startup_progress, '_launch', lambda _: Child())
    if stage == 'shared_stop':
        monkeypatch.setattr(managed_network_stop_startup, 'open_or_initialize_windows_user_stop', fail)
    else:
        monkeypatch.setattr(bootstrap if stage == 'register_pages' else ui, stage, fail)
    with isolated_test_workspace(workspace(tmp_path)), pytest.raises(OSError, match='synthetic'):
        bootstrap.main(args)
    assert pipe.closed
    assert events == ['claim', 'reaped', 'release']


@pytest.mark.parametrize('shown', [False, True])
def test_nicegui_hard_exit_reports_failure_only_before_shown(
        tmp_path, monkeypatch, native_launch, shown):
    from nicegui import ui

    args, _, handlers, _, _ = native_launch
    callbacks, waits = [], []
    pipe = BytesIO()

    class Child:
        stdin = pipe

        def wait(self, timeout=None):
            if pipe.closed:
                waits.append('reaped')
                return 0
            waits.append(pipe.getvalue())
            assert 0 < timeout < 60
            raise subprocess.TimeoutExpired('startup progress', timeout)

    def run(**_kwargs):
        # NiceGUI's native watchdog runs atexit callbacks before os._exit.
        assert len(callbacks) == 1
        if shown:
            handlers['shown']()
        handler, argument = callbacks.pop()
        handler(argument)
        assert pipe.closed

    monkeypatch.setattr(native_startup_progress, '_launch', lambda _: Child())
    monkeypatch.setattr(atexit, 'register', lambda fn, arg: callbacks.append((fn, arg)))
    monkeypatch.setattr(ui, 'run', run)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(args) == 0
    assert waits == (['reaped'] if shown else [b'W', 'reaped']) and not callbacks


_HEADLESS_WORKER = '''
import runpy, sys
progress = runpy.run_path(sys.argv[1])
if sys.argv[2] == 'no-console':
    sys.stdin = None
def show(bounds, ended, errors):
    assert bounds == (-1800, 200, 380, 130)
    print('ready', file=sys.stderr, flush=True)
    if sys.argv[2] == 'error':
        assert errors.get(timeout=5) == progress['_FAILED'][b'P']
        print('error', file=sys.stderr, flush=True)
    if sys.argv[2] == 'busy':
        from threading import Event
        Event().wait(5)  # Simulate a modal dispatch that does not process EOF.
    assert ended.wait(5)
    print('eof', flush=True)
raise SystemExit(progress['worker_main'](sys.argv[3:], show=show))
'''


def _worker_command(mode):
    return [sys.executable, '-I', '-S', '-B', '-c', _HEADLESS_WORKER,
            native_startup_progress.__file__, mode, '-1800', '200', '380', '130']


@pytest.mark.parametrize('mode', ['normal', 'no-console', 'error'])
def test_child_exits_on_real_pipe_eof(mode):
    with subprocess.Popen(_worker_command(mode), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=subprocess.CREATE_NO_WINDOW) as child:
        lines = Queue()

        def collect_stderr():
            for line in child.stderr:
                lines.put(line.strip())

        reader = Thread(target=collect_stderr, daemon=True)
        reader.start()
        try:
            assert lines.get(timeout=8) == b'ready'
            if mode == 'error':
                child.stdin.write(b'P')
                child.stdin.flush()
                assert lines.get(timeout=8) == b'error'
            assert child.poll() is None
        finally:
            child.stdin.close()
        assert child.wait(timeout=8) == 0
        reader.join(timeout=1)
        assert child.stdout.read().strip() == b'eof'


@pytest.mark.parametrize('mode', ['normal', 'error', 'busy'])
def test_child_exits_when_parent_dies_without_closing_pipe_in_python(mode):
    parent = '''
import os, subprocess, sys
child = subprocess.Popen(sys.argv[1:], stdin=subprocess.PIPE, stderr=subprocess.PIPE)
assert child.stderr.readline().strip() == b'ready'
if 'error' in sys.argv[1:]:
    child.stdin.write(b'P')
    child.stdin.flush()
    assert child.stderr.readline().strip() == b'error'
os._exit(0)
'''
    result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', parent, *_worker_command(mode)],
                            capture_output=True, timeout=12, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0
    assert result.stdout.strip() == (b'' if mode == 'busy' else b'eof')


def test_frozen_entry_dispatches_worker_before_crash_logging(monkeypatch):
    from pixivvault_nicegui import crash_entry, crash_evidence

    monkeypatch.setattr(sys, 'argv', ['app.exe', native_startup_progress.WORKER_FLAG, 'worker-args'])
    monkeypatch.setattr(crash_evidence, 'install', lambda: pytest.fail('unexpected crash logging'))
    monkeypatch.setattr(native_startup_progress, 'worker_main',
                        lambda args: 12 if args == ['worker-args'] else 1)
    assert crash_entry.main() == 12


@pytest.mark.parametrize('failed', [False, True])
def test_parent_terminates_and_reaps_an_unresponsive_child(monkeypatch, failed):
    from types import SimpleNamespace

    calls = []
    pipe = BytesIO()

    def wait(timeout=None):
        calls.append(('wait', timeout, pipe.closed))
        if timeout is not None:
            raise subprocess.TimeoutExpired('startup progress', timeout)
        return 1

    child = SimpleNamespace(stdin=pipe, wait=wait, terminate=lambda: calls.append('terminate'))
    progress = native_startup_progress.StartupProgress()
    monkeypatch.setattr(native_startup_progress, '_launch', lambda _: child)
    progress.start(None, SimpleNamespace(on=lambda *args: None))
    progress.finish(failed)
    progress.close()
    assert [call[2] for call in calls if isinstance(call, tuple)] == ([False, True, True]
                                                                    if failed else [True, True])
    assert calls[-2:] == ['terminate', ('wait', None, True)]
