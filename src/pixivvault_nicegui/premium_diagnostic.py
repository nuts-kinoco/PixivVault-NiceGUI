"""Bounded, credential-free observation of activation verification."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import threading

from .managed_downloads import _safe_path

REASONS = frozenset(("rate-limited", "payout-limit", "backoff", "account-cooldown",
                     "borrowed-rate-limited", "borrow-accounts-cooling-down", "busy",
                     "pixiv-network-busy"))
STAGES = frozenset(("setup", "probe", "budget", "refresh", "payout", "oauth", "search", "commit", "legacy-verification"))
_current = ContextVar("premium_diagnostic", default=None)
_lock = threading.Lock()

@contextmanager
def observation():
    state = {"stage": "setup", "communication": "not-sent", "http_status": None, "received_429": False}
    token = _current.set(state)
    try:
        yield state
    finally:
        _current.reset(token)

def stage(name):
    state = _current.get()
    if state is not None and name in STAGES:
        state.update(stage=name, communication="not-sent", http_status=None)

def status_observed(status):
    state = _current.get()
    if state is not None and type(status) is int and 100 <= status <= 599:
        state.update(communication="http-response", http_status=status)
        if status == 429:
            state["received_429"] = True

def local_refusal(code):
    # A refusal after an earlier request belongs to a new local operation.
    state = _current.get()
    if state is not None:
        state.update(communication="not-sent", http_status=None)

def send_started():
    state = _current.get()
    if state is not None:
        state.update(communication="sent-no-response", http_status=None)

def classify(state, code=None):
    if state["communication"] == "http-response":
        result = "http-" + str(state["http_status"])
        return result + "-after-429" if state["received_429"] and state["http_status"] != 429 else result
    if state["received_429"]:
        return state["communication"] + "-after-429"
    return state["communication"]

def record(root, vault_root, code, state):
    """Persist only allowlisted fields; recording never changes activation."""
    if root is None:
        return
    try:
        if root.resolve().is_relative_to(vault_root.resolve()):
            return
        path = root / "premium-verification-diagnostic.json"
        entry = {"time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "stage": state["stage"], "reason": code if code in REASONS else "other-error",
                 "communication": state["communication"], "http_status": state["http_status"],
                 "received_429": state["received_429"]}
        with _lock:
            _safe_path(path, file=True)
            try:
                with path.open(encoding="utf-8") as stream:
                    old = json.load(stream)
                if type(old) is list:
                    entries = old
                elif (type(old) is dict and old.get("reason") in REASONS
                      and old.get("category") in {"http-429", "not-sent", "unknown"}):
                    was_429 = old["category"] == "http-429"
                    entries = [{"time": old.get("time"), "stage": "legacy-verification",
                                "reason": old["reason"],
                                "communication": "http-response" if was_429 else "undetermined",
                                "http_status": 429 if was_429 else None, "received_429": was_429}]
                else:
                    entries = []
            except (OSError, ValueError):
                entries = []
            # Do not copy arbitrary data from a damaged or older file.
            keys = set(entry)
            entries = [e for e in entries[-19:] if type(e) is dict and set(e) == keys
                       and e.get("stage") in STAGES and e.get("reason") in REASONS | {"other-error"}
                       and e.get("communication") in {"not-sent", "sent-no-response", "http-response", "undetermined"}
                       and (e.get("http_status") is None or type(e.get("http_status")) is int and 100 <= e["http_status"] <= 599)
                       and type(e.get("received_429")) is bool
                       and type(e.get("time")) is str and len(e["time"]) == 20
                       and all(c in "0123456789TZ-:" for c in e["time"])]
            with path.open("w", encoding="utf-8") as stream:
                json.dump((entries + [entry])[-20:], stream, separators=(",", ":"))
    except Exception:
        pass
