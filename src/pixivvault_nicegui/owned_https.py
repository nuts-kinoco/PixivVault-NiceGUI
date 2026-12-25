"""HTTPS response parsing and socket ownership shared by Pixiv transports.

The response parser reports STOP evidence before headers or, when needed,
when the body supplies the classification. The bounded HTTPS pool keeps its
original socket fence until disposal.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import lru_cache
from html.parser import HTMLParser
import http.client
import io
from itertools import zip_longest
from math import inf
import re
from select import select
import socket
import ssl
import sys
from threading import Event, RLock, Thread, Timer, current_thread
import time
from urllib.request import HTTPSHandler

from .vault_socket_fence import SocketFence, SocketFenceError


STOP_STATUSES = frozenset({401, 403, 429})
_HTTP_STOP_OBSERVER = ContextVar('pixivvault_http_stop_observer', default=None)

_context_lock = RLock()
_trust_clock = time.monotonic
_TRUST_REFRESH_SECONDS = 300
_IDLE_SECONDS = 30
_CONNECT_FALLBACK_SECONDS = 3.0


_HTML_START = re.compile(rb'(?:\xef\xbb\xbf)?\s*<')


class _VerificationPage(HTMLParser):
    """Look for a verification prompt or active challenge, not arbitrary page text."""

    challenge = False
    tag = ''

    def handle_starttag(self, tag, attrs):
        self.tag = tag
        fields = {key: (value or '').casefold() for key, value in attrs}
        classes = fields.get('class', '').split()
        if (any(c in ('g-recaptcha', 'h-captcha', 'cf-turnstile', 'captcha-container') for c in classes)
                or fields.get('id') in ('captcha', 'captcha-container', 'cf-challenge-running')
                or (tag in ('input', 'form', 'iframe') and
                    any('captcha' in fields.get(key, '') for key in ('id', 'name', 'action', 'src')))
                or (tag == 'form' and fields.get('id') == 'challenge-form')
                or (tag == 'script' and '/cdn-cgi/challenge-platform/' in fields.get('src', ''))):
            self.challenge = True

    def handle_endtag(self, tag):
        self.tag = ''

    def handle_data(self, data):
        if self.tag == 'script' and re.search(r'\bwindow\._cf_chl_opt\s*=', data):
            self.challenge = True
        if self.tag in ('script', 'style'):
            return
        text = ' '.join(data.casefold().split())
        if (re.search(r"\b(?:verify|confirm|prove) (?:that )?you(?: are|'re) "
                      r"(?:(?:a )?human|not a robot)\b", text)
                or re.search(r'\b(?:complete|solve|enter) (?:the |a )?(?:re|h)?captcha\b', text)
                or re.fullmatch(r'(?:are you (?:a )?human|human verification|'
                                r'(?:re|h)?captcha (?:required|challenge|verification))[.!?]?', text)
                or '人間であることを確認' in text or '私はロボットではありません' in text
                or (self.tag in ('title', 'h1', 'h2', 'body', 'html')
                    and text in ('captcha', 'recaptcha', 'hcaptcha'))):
            self.challenge = True


def reject_verification_page(body, *, observe_status=None):
    """Publish a body-proven 403 inside the current request, before socket teardown."""
    # Avoid copying large media or interpreting JSON strings as HTML.
    if not _HTML_START.match(body, endpos=65536):
        return
    parser = _VerificationPage()
    try:
        parser.feed(body[:65536].decode('utf-8', errors='replace'))
    except (AssertionError, ValueError):
        # Malformed markup alone is not evidence of a challenge.
        pass
    if parser.challenge:
        from .pixiv_read_client import HTTPStatusRejected
        if observe_status is not None:
            observe_status(403)
        _EarlyObservedHTTPResponse._observe_stop(403)
        raise HTTPStatusRejected(403)


def connect_candidates(addresses):
    """Alternate families in resolver preference order, keeping each family's order."""
    families = {}
    for info in addresses:
        families.setdefault(info[0], []).append(info)
    pending = len(addresses)
    for group in zip_longest(*families.values()):
        for info in group:
            if info is not None:
                pending -= 1
                # Only TCP connect is capped, and only while another address remains.
                yield info, _CONNECT_FALLBACK_SECONDS if pending else inf


def status_line_unverified(owner):
    """Response bytes arrived without a complete, usable status line."""
    return (getattr(owner, 'response_started', False)
            and not getattr(owner, 'status_line_complete', False))


def _trust_epoch():
    return int(_trust_clock() // _TRUST_REFRESH_SECONDS)


@lru_cache(maxsize=1)
def _default_context(trust_epoch):
    # Cache only the current interval. SSLContexts are configured at creation
    # and never mutated after publication.
    return ssl.create_default_context()


class HTTPSOwner:
    """One connection lifetime with a refreshed watchdog for each attempt."""
    def __init__(self, timeout, deadline, host, port, *, idle_timeout=None):
        self.timeout, self.deadline = timeout, deadline
        self.idle_timeout = idle_timeout
        self._idle_deadline = None
        self._watchdog_lock = RLock()
        self._stopped = False
        self.host, self.port = host, port
        self._http_status_observer = None
        self.status_line_status = None
        self._before_send = None
        self._send_guard = nullcontext
        self.keep_alive = False
        self.reused_dispatch = False
        self.reused_disconnect = False
        self.response_started = False
        self.send_started = False
        self.trust_epoch = _trust_epoch()
        self.idle_until = 0.0
        self.fence = SocketFence()
        self.epoch = self.fence.snapshot()
        self.connections, self.responses, self.sockets, self.registrations = [], [], [], []
        self.timer = None

    def active_deadline(self):
        with self._watchdog_lock:
            if self._idle_deadline is None:
                return self.deadline
            return min(self.deadline, self._idle_deadline)

    def note_progress(self):
        if self.idle_timeout is None:
            return
        now = time.monotonic()
        with self._watchdog_lock:
            if self._idle_deadline is None or now >= min(self.deadline, self._idle_deadline):
                return
            self._idle_deadline = min(self.deadline, now + self.idle_timeout)

    def abort(self):
        try:
            self.fence.invalidate()
        except BaseException as error:
            self.fence.mark_close_unverified(error)

    def check(self):
        if time.monotonic() >= self.active_deadline():
            self.abort()
            raise TimeoutError('HTTPS request interrupted')
        try:
            self.fence.require_healthy(self.epoch)
        except SocketFenceError:
            raise TimeoutError('HTTPS request interrupted') from None

    def remaining(self):
        self.check()
        return max(.001, min(self.timeout, self.active_deadline() - time.monotonic()))

    def _schedule_watchdog(self, target):
        timer = Timer(
            max(0, target - time.monotonic()),
            self.abort if self.idle_timeout is None else self._watchdog_fire,
        )
        timer.daemon = True
        self.timer = timer
        timer.start()

    def _watchdog_fire(self):
        with self._watchdog_lock:
            if self._stopped:
                return
            target = self.active_deadline()
            if time.monotonic() < target:
                self._schedule_watchdog(target)
                return
        self.abort()

    def start(self):
        with self._watchdog_lock:
            self._stopped = False
            self._idle_deadline = (
                None if self.idle_timeout is None
                else min(self.deadline, time.monotonic() + self.idle_timeout)
            )
            target = self.active_deadline()
        self.check()
        with self._watchdog_lock:
            if not self._stopped:
                self._schedule_watchdog(target)

    def addresses(self):
        # DNS cannot be interrupted through a socket we own. This resolver can
        # only return addresses; it never allocates/connects a request socket.
        ready, result = Event(), {}
        host, port = self.host, self.port
        def resolve():
            try:
                result['addresses'] = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
            except Exception:
                result['failed'] = True
            finally:
                ready.set()
        resolver = Thread(target=resolve, name='pixiv-https-dns', daemon=True)
        resolver.start()
        while not ready.wait(min(.05, self.remaining())):
            self.check()
        self.check()
        if result.get('failed') or not result.get('addresses'):
            raise OSError('HTTPS address unavailable')
        return result['addresses']

    def response(self, response):
        if not any(previous is response for previous in self.responses):
            self.responses.append(response)
        return response

    def release_candidate(self, sock, registration):
        with self.fence.cleanup():
            try:
                sock.close()
                registration.__exit__(None, None, None)
            except BaseException as error:
                self.fence.mark_close_unverified(error, registration=registration)
                raise TimeoutError('HTTPS request interrupted') from None
            self.sockets.remove(sock)
            self.registrations.remove(registration)

    def stop_timer(self):
        while True:
            with self._watchdog_lock:
                self._stopped = True
                timer = self.timer
                self.timer = None
            if timer is None:
                break
            timer.cancel()
            if timer.ident is not None and timer is not current_thread():
                timer.join()
        self._http_status_observer = None

    def prepare_idle(self):
        if len(self.responses) != 1 or len(self.connections) != 1:
            return False
        response, connection = self.responses[0], self.connections[0]
        if (connection.sock is None or not response.isclosed() or response.will_close
                or response.length not in (None, 0)):
            return False
        lengths = response.headers.get_all("Content-Length", [])
        encodings = response.headers.get_all("Transfer-Encoding", [])
        connection_tokens = [token.strip().lower()
                             for value in response.headers.get_all("Connection", [])
                             for token in value.split(",")]
        if ("close" in connection_tokens
                or (response.chunked and (lengths or [v.lower() for v in encodings] != ["chunked"]))
                or (not response.chunked and (encodings or len(lengths) != 1))):
            return False
        # http.client retains the completed, closed response until its next
        # request. The result has already copied any needed response metadata.
        response.headers = response.msg = response.url = response.reason = None
        self.responses.clear()
        return True

    def idle_usable(self):
        if time.monotonic() >= self.idle_until or self.trust_epoch != _trust_epoch():
            return False
        sock = self.connections[0].sock
        try:
            # A peer close or unsolicited data makes this socket unsuitable.
            # There is no recheck/replay once a new request has begun.
            return sock is not None and not sock.pending() and not select([sock], [], [], 0)[0]
        except (OSError, ValueError):
            return False

    def cleanup(self):
        self.stop_timer()
        failure = None
        with self.fence.cleanup():
            # The HTTPResponse fp is an owning alias, even when urllib has
            # detached/closed the HTTPSConnection's socket reference.
            for resource in (*reversed(self.responses), *reversed(self.connections),
                             *reversed(self.sockets)):
                try:
                    close = getattr(resource, 'close', None)
                    if callable(close):
                        close()
                    else:
                        resource.__exit__(None, None, None)
                except BaseException as error:
                    if failure is None:
                        failure = error
            if failure is not None:
                for registration in self.registrations:
                    self.fence.mark_close_unverified(failure, registration=registration)
                if not self.registrations:
                    self.fence.mark_close_unverified(failure)
            else:
                for registration in reversed(self.registrations):
                    try:
                        registration.__exit__(None, None, None)
                    except BaseException as error:
                        self.fence.mark_close_unverified(error, registration=registration)
        if self.fence.revocation_unverified:
            self.abort()
            raise TimeoutError('HTTPS request interrupted')


class _CompleteHeaderReader:
    def __init__(self, stream):
        self._stream = stream

    def readline(self, limit):
        line = self._stream.readline(limit)
        if len(line) < limit and not line.endswith(b'\r\n'):
            raise ConnectionError('incomplete HTTPS response headers')
        return line


class _EarlyObservedHTTPResponse(http.client.HTTPResponse):
    """Report parsed numeric status before http.client parses headers.

    HTTPResponse.begin() invokes _read_status() before parse_headers(). A
    malformed oversized header can raise before urllib returns the response,
    so waiting for getcode() silently loses a received 401/403/429.
    """

    def __init__(self, sock, *args, owner, pixiv_stop=True, deferred_stop=None, **kwargs):
        super().__init__(sock, *args, **kwargs)
        self._read_socket = sock
        self._status_owner = owner
        self._pixiv_stop = pixiv_stop
        self._deferred_stop = deferred_stop
        self._pending_stop = None
        self._strict_403_framing = False

    def read1(self, size=-1):
        # The response file can still own the socket after http.client or
        # urllib drops the connection's reference. In particular on Windows,
        # shutdown through the fence need not wake a read already in select.
        if self.fp is not None:
            self._read_socket.settimeout(self._status_owner.remaining())
        return super().read1(size)

    def begin(self):
        stream = self.fp
        try:
            super().begin()
        except OSError:
            if self._strict_403_framing:
                self._status_owner._single_work_403_headers_incomplete = True
            raise
        finally:
            if self._strict_403_framing:
                self.fp = stream
        if (self._strict_403_framing and not self.chunked
                and self.headers.get('Transfer-Encoding', '').strip().lower() == 'chunked'):
            # Use the same optional whitespace as the 403 framing check.
            self.chunked = True
            self.chunk_left = None
            self.length = None

    def _get_chunk_left(self):
        if self._strict_403_framing and self.chunk_left == 0:
            if self._safe_read(2) != b'\r\n':
                raise http.client.IncompleteRead(b'')
            self.chunk_left = None
        return super()._get_chunk_left()

    def _read_next_chunk_size(self):
        if not self._strict_403_framing:
            return super()._read_next_chunk_size()
        line = self.fp.readline(http.client._MAXLINE + 1)
        if len(line) > http.client._MAXLINE:
            raise http.client.LineTooLong("chunk size")
        size = line[:-2].partition(b';')[0]
        if not line.endswith(b'\r\n') or not re.fullmatch(rb'[0-9a-fA-F]+', size):
            raise http.client.IncompleteRead(b'')
        return int(size, 16)

    def _read_and_discard_trailer(self):
        if not self._strict_403_framing:
            return super()._read_and_discard_trailer()
        # http.client accepts EOF after a zero chunk. A 403 needs a
        # positively complete response before clearing the deferred STOP.
        if http.client._read_headers(self.fp)[-1] != b'\r\n':
            raise http.client.IncompleteRead(b'')

    def _read_status(self):
        owner = self._status_owner
        owner.status_line_complete = False
        if not owner.response_started:
            # A single buffered read distinguishes empty EOF/reset from a
            # partial status line whose later recv may fail.
            if not self.fp.peek(1):
                raise http.client.RemoteDisconnected("HTTPS peer disconnected before response")
            owner.response_started = True
        stream = self.fp
        line = stream.readline(http.client._MAXLINE + 1)
        self.fp = io.BytesIO(line)
        try:
            version, status, reason = super()._read_status()
        finally:
            self.fp = stream
        complete = line.endswith(b'\n') and version in ('HTTP/1.0', 'HTTP/1.1')
        owner.status_line_complete = complete and 200 <= status <= 599
        if 100 <= status <= 599 and version.startswith('HTTP/1.'):
            owner.status_line_status = status
            try:
                if self._pixiv_stop and status in STOP_STATUSES:
                    self._strict_403_framing = (
                        complete and status == 403 and getattr(owner, '_defer_single_work_403', False)
                    )
                    deferred = status == self._deferred_stop or self._strict_403_framing
                    if deferred:
                        self._pending_stop = status
                    try:
                        before_evidence = getattr(owner, '_before_stop_evidence', None)
                        if before_evidence is not None:
                            before_evidence(status, complete=complete)
                    finally:
                        self._observe_stop(status, deferred=deferred)
            finally:
                # The caller still needs the status to translate I/O errors
                # if persisting it interrupted the parser.
                observer = owner._http_status_observer
                if observer is not None:
                    observer(status, complete=complete)
        if not complete:
            raise http.client.BadStatusLine('invalid or incomplete HTTPS status line')
        if self._strict_403_framing:
            self.fp = _CompleteHeaderReader(stream)
        return version, status, reason

    @staticmethod
    def _observe_stop(status, *, deferred=False):
        observer = _HTTP_STOP_OBSERVER.get()
        if observer is not None:
            observer(status, deferred=deferred)

    def resolve_stop_body(self, body, is_challenge):
        if self._pending_stop is not None and is_challenge(body):
            self._observe_stop(self._pending_stop)


class ObservedHTTPSConnection(http.client.HTTPSConnection):
    """Every product HTTP client uses the same response type before parsing."""

    def __init__(self, host, *args, owner, track_response=None,
                 pixiv_stop=True, deferred_stop=None, **kwargs):
        super().__init__(host, *args, **kwargs)

        def response_factory(*response_args, **options):
            response = _EarlyObservedHTTPResponse(
                *response_args, owner=owner, pixiv_stop=pixiv_stop,
                deferred_stop=deferred_stop, **options)
            # Register owned responses before begin() can block on headers.
            return track_response(response) if track_response is not None else response

        self.response_class = response_factory


class OwnedHTTPSConnection(ObservedHTTPSConnection):
    def __init__(self, host, *, owner, **kwargs):
        super().__init__(host, owner=owner, track_response=owner.response, **kwargs)
        self.owner = owner
        owner.connections.append(self)

    def connect(self):
        owner = self.owner
        owner.check()
        if self.host != owner.host or self.port != owner.port or self._tunnel_host is not None:
            raise OSError('HTTPS destination unavailable')
        self.auto_open = 0  # One connection path; never replay a sent request.
        raw = None
        for (family, kind, protocol, unused, address), cap in connect_candidates(owner.addresses()):
            owner.check()
            candidate = socket.socket(family, kind, protocol)
            owner.sockets.append(candidate)
            registration = owner.fence.register(candidate, owner.epoch)
            registration.__enter__()
            owner.registrations.append(registration)
            try:
                candidate.settimeout(min(owner.remaining(), cap))
                candidate.connect(address)
            except OSError:
                owner.release_candidate(candidate, registration)
                owner.check()
                continue  # TCP connect failed before any HTTP request bytes existed.
            raw = candidate
            owner.fence.activate(raw, owner.epoch)
            break
        if raw is None:
            raise OSError('HTTPS connection unavailable')
        owner.check()
        # Assign the TLS owner before handshake, so failure/cancel closes it too.
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host,
                                              do_handshake_on_connect=False)
        self.sock.settimeout(owner.remaining())
        self.sock.do_handshake()
        owner.check()

    def send(self, data):
        before_send = self.owner._before_send
        if before_send is None:
            return super().send(data)
        # Checked product requests use bounded bytes. For a checked POST
        # the header and body can be sent in separate calls.
        if not isinstance(data, bytes):
            raise TypeError('checked request requires HTTP bytes')
        if self.sock is None:
            if not self.auto_open:
                return super().send(data)
            self.connect()
        sendall = self.sock.sendall
        sys.audit("http.client.send", self, data)
        with self.owner._send_guard():
            before_send()
            self.owner.send_started = True
            return sendall(data)

    def getresponse(self):
        self.owner.check()
        if self.sock is not None:
            self.sock.settimeout(self.owner.remaining())
        return super().getresponse()


class OwnedHTTPSHandler(HTTPSHandler):
    def __init__(self, owner):
        if owner is not None and owner.connections:
            context = owner.connections[0]._context
        else:
            with _context_lock:
                epoch = _trust_epoch()
                context = _default_context(epoch)
            if owner is not None:
                owner.trust_epoch = epoch
        super().__init__(context=context)
        self.owner = owner

    def https_open(self, request):
        if self.owner.keep_alive:
            return self._persistent_open(request)

        def connection(host, **kwargs):
            return OwnedHTTPSConnection(host, owner=self.owner, **kwargs)
        return self.do_open(connection, request, context=self._context)

    def _persistent_open(self, request):
        owner = self.owner
        headers = {name.title(): value for name, value in
                   (request.headers | request.unredirected_hdrs).items()}
        if (request.host != owner.host or headers.get("Host") != owner.host
                or request._tunnel_host is not None):
            raise OSError("HTTPS destination unavailable")
        connection = (owner.connections[0] if owner.connections else OwnedHTTPSConnection(
            request.host, context=self._context, owner=owner, timeout=request.timeout))
        remaining = owner.remaining()
        if connection.sock is not None:
            connection.sock.settimeout(remaining)
            # From here a failure can follow a partially sent GET.
            owner.reused_dispatch = True
        headers["Connection"] = "keep-alive"
        try:
            connection.request("GET", request.selector, headers=headers)
            response = connection.getresponse()
        except (ConnectionError, ssl.SSLEOFError, ssl.SSLZeroReturnError):
            owner.reused_disconnect = owner.reused_dispatch and not owner.response_started
            raise
        response.url = request.full_url
        response.msg = response.reason
        return response


class OwnedHTTPSPool:
    """Own default HTTP I/O without owning the reader/writer that borrows it.

    close() revokes active I/O. A caller that requires drain confirmation must
    also wait for its request workers and active_count to reach zero.
    """
    def __init__(self):
        self._lock = RLock()
        # Serialize only checkout/retirement. A replacement must wait for
        # proof of retirement (or poison), but readers of pool state and
        # active owners returning their lease need not wait on socket close.
        self._checkout_lock = RLock()
        self._owners, self._retained = set(), set()
        self._idle = None
        self._expiry_timer = None
        self._idle_notice_gate = None
        self._closed = self._poisoned = False

    @property
    def closed(self):
        with self._lock:
            return self._closed

    @property
    def revocation_unverified(self):
        with self._lock:
            return self._poisoned or any(owner.fence.revocation_unverified
                                         for owner in self._owners)

    @property
    def active_count(self):
        with self._lock:
            return len(self._owners)

    def close(self):
        # Publish closure and revoke active I/O before waiting for any
        # unrelated retirement to finish at checkout.
        with self._lock:
            self._closed = True
            owners = tuple(self._owners | self._retained)
        for owner in owners:
            owner.abort()
        with self._checkout_lock:
            with self._lock:
                idle, self._idle = self._idle, None
                if self._expiry_timer is not None:
                    self._expiry_timer.cancel()
                    self._expiry_timer = None
            if idle is not None:
                self._discard_idle(idle)
            with self._lock:
                self._poisoned = self._poisoned or any(owner.fence.revocation_unverified
                                                      for owner in owners)

    def _retire_owner(self, owner):
        failed = True
        try:
            owner.cleanup()
            failed = False
        finally:
            with self._lock:
                self._owners.discard(owner)
                if failed or owner.fence.revocation_unverified:
                    self._poisoned = True
                    self._retained.add(owner)
        if owner.fence.revocation_unverified:
            raise TimeoutError('HTTPS cleanup unverified')

    def _discard_idle(self, owner):
        from .gate_refusal_state import gate_request_route
        from .managed_network_stop_gate import ManagedNetworkGateStorageError, _run_gate_cleanup

        # The expiry timer runs outside a request context. Public CDN sets
        # its physical owner before making the pool available to GET.
        gate = self._idle_notice_gate
        route = gate_request_route((None, gate)) if gate is not None else nullcontext()
        try:
            with route:
                _run_gate_cleanup(lambda: self._retire_owner(owner),
                                  'owned HTTPS cleanup failed', recheckable=False)
        except ManagedNetworkGateStorageError:
            # The pool is poisoned. The next checkout reports that refusal.
            pass

    def _require_checkout(self):
        if self._closed:
            raise TimeoutError('HTTPS request interrupted')
        if self.revocation_unverified:
            from .managed_network_stop_gate import _gate_cleanup_failure
            raise _gate_cleanup_failure('owned HTTPS cleanup unverified', recheckable=False)

    def _arm_expiry(self, deadline):
        timer = Timer(max(0, deadline - time.monotonic()), self._expire_idle)
        timer.daemon = True
        try:
            timer.start()
        except RuntimeError:
            return  # The checkout deadline and close still discard the socket.
        self._expiry_timer = timer

    def _expire_idle(self):
        with self._checkout_lock:
            with self._lock:
                self._expiry_timer = None
                idle = self._idle
                if self._closed or idle is None:
                    return
                if time.monotonic() < idle.idle_until:
                    self._arm_expiry(idle.idle_until)
                    return
                self._idle = None
            self._discard_idle(idle)

    @contextmanager
    def session(self, *, timeout, deadline, host, port, keep_alive=False, idle_timeout=None):
        with self._checkout_lock:
            owner = None
            with self._lock:
                self._require_checkout()
                if (keep_alive and self._idle is not None
                        and (self._idle.host, self._idle.port) == (host, port)):
                    owner, self._idle = self._idle, None
            if owner is not None and not owner.idle_usable():
                self._discard_idle(owner)
                owner = None
            with self._lock:
                healthy = not self._closed and not self.revocation_unverified
                if healthy:
                    if owner is None:
                        owner = HTTPSOwner(timeout, deadline, host, port, idle_timeout=idle_timeout)
                    else:
                        owner.timeout, owner.deadline = timeout, deadline
                        owner.idle_timeout = idle_timeout
                        owner._idle_deadline = None
                        owner._stopped = False
                        owner.reused_dispatch = False
                        owner.reused_disconnect = False
                        owner.response_started = False
                        owner.send_started = False
                    owner.keep_alive = keep_alive
                    self._owners.add(owner)
            if not healthy:
                if owner is not None:
                    self._discard_idle(owner)
                self._require_checkout()
        from .managed_network_stop_gate import _gate_cleanup
        parked = False

        def retire_owner():
            if not parked:
                self._retire_owner(owner)

        with _gate_cleanup(retire_owner, 'owned HTTPS cleanup failed', recheckable=False):
            owner.start()
            yield owner
            owner.stop_timer()
            owner.check()
            with self._lock:
                if self._closed:
                    raise TimeoutError('HTTPS request interrupted')
                if keep_alive and self._idle is None and owner.prepare_idle():
                    self._owners.remove(owner)
                    owner.idle_until = time.monotonic() + _IDLE_SECONDS
                    self._idle = owner
                    parked = True
                    # A running timer will observe the latest idle deadline
                    # when it wakes, so a warm GET need not start a new thread.
                    if self._expiry_timer is None:
                        self._arm_expiry(owner.idle_until)
        if not parked:
            owner.check()
