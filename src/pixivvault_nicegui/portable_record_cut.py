"""A short publication barrier. Owner locks still define ordering *between* writers.

Synchronous writers may overlap; the portable snapshot reserves all of its domains
at once before enter/copy/verify. Never register a fetch, decode or wait for a job.
For native media, nested authors/queues share their configured storage domain.
"""
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
import os
from threading import Condition, local
from time import monotonic

_cond = Condition()
_active = {}
_frozen = {}
_thread = local()

def _reset_after_fork():
    global _cond, _thread
    _cond, _thread = Condition(), local()
    _active.clear()
    _frozen.clear()
if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_after_fork)

def domain(path):
    if path is None: return None
    from .fs_paths import logical_path
    from .native_profile import STORAGE_FOLDER
    path = logical_path(Path(path))
    for parent in (path, *path.parents):
        if parent.name.casefold() == STORAGE_FOLDER.casefold():
            path = parent
            break
    return os.path.normcase(os.path.abspath(path))

@contextmanager
def record_scope(path, *, blocking=True):
    key=domain(path)
    owned=getattr(_thread,'owned',set())
    capturing=getattr(_thread,'capturing',set())
    if key is None or key in owned or key in capturing:
        yield
        return
    with _cond:
        until=monotonic()+30.0
        while _frozen.get(key):
            remaining=until-monotonic()
            if not blocking or remaining<=0:
                raise ValueError('portable record snapshot busy')
            _cond.wait(remaining)
        _active[key]=1+_active.get(key,0)
    _thread.owned=owned|{key}
    try:
        yield
    finally:
        _thread.owned=owned
        with _cond:
            _active[key]-=1
            if not _active[key]:del _active[key]
            _cond.notify_all()

def record_commit(resolve):
    def decorate(fn):
        @wraps(fn)
        def call(owner,*args,**kwargs):
            with record_scope(resolve(owner)):
                return fn(owner,*args,**kwargs)
        return call
    return decorate

@contextmanager
def snapshot(paths):
    keys={domain(p) for p in paths if p is not None}
    if keys & getattr(_thread,'owned',set()):
        raise ValueError('cannot snapshot inside a record transaction')
    with _cond:
        until=monotonic()+30.0
        while any(_active.get(k) or _frozen.get(k) for k in keys):
            remaining=until-monotonic()
            if remaining<=0:raise ValueError('record publication did not settle')
            _cond.wait(remaining)
        _frozen.update(dict.fromkeys(keys,True))
    old=getattr(_thread,'capturing',set());_thread.capturing=old|keys
    try:
        yield
    finally:
        _thread.capturing=old
        with _cond:
            for k in keys:del _frozen[k]
            _cond.notify_all()
