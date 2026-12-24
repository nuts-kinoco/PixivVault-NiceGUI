"""Bounded, credential-free observation of one activation verification."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import threading

from .managed_downloads import _safe_path

REASONS = frozenset(('rate-limited', 'payout-limit', 'backoff', 'account-cooldown',
                     'borrowed-rate-limited', 'borrow-accounts-cooling-down', 'busy',
                     'pixiv-network-busy'))
_current = ContextVar('premium_diagnostic', default=None)
_lock = threading.Lock()


@contextmanager
def observation():
    state = {'status': False, 'received_429': False, 'local': None}
    token = _current.set(state)
    try:
        yield state
    finally:
        _current.reset(token)


def status_observed(status):
    state = _current.get()
    if state is not None and type(status) is int and 100 <= status <= 599:
        state['status'] = True
        if status == 429:
            state['received_429'] = True


def local_refusal(code):
    state = _current.get()
    if state is not None:
        state['local'] = code


def send_started():
    state = _current.get()
    if state is not None:
        state['local'] = None


def classify(state, code):
    if state['received_429']:
        return 'http-429'
    if state['local'] == code:
        return 'not-sent'
    return 'unknown'


def record(root, vault_root, code, state):
    """Keep only fixed, validated fields; diagnostic failure never affects activation."""
    if root is None or code not in REASONS:
        return
    try:
        if root.resolve().is_relative_to(vault_root.resolve()):
            return
        path = root / 'premium-verification-diagnostic.json'
        entry = {'time': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                 'stage': 'verification', 'reason': code,
                 'category': classify(state, code),
                 'http_status': 'present' if state['status'] else 'not-observed'}
        with _lock:
            _safe_path(path, file=True)
            # One bounded latest record is sufficient for recovery after restart.
            with path.open('w', encoding='utf-8') as stream:
                json.dump(entry, stream, separators=(',', ':'))
    except Exception:
        pass
