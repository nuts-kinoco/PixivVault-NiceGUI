"""Isolated Shaft/OAuth/search transport. Never borrows a Cookie session.

The request callable is explicit and can be entirely synthetic. No network
happens on construction. Profiles are explicit deployment inputs; credentials
are never put in a repr, exception, log, UI status, or source defaults.
"""
from dataclasses import dataclass, field
from contextlib import contextmanager, nullcontext
from datetime import datetime
from functools import cached_property
from types import SimpleNamespace
import hashlib
import hmac
import json
import math
import re
import threading
from time import monotonic, sleep
from urllib.parse import parse_qsl, urlencode, urlsplit
from .external_vault import (VaultError, _FirstPayoutGateBusy, _ScopedReadNotSent, _SharedGateBusy, TOKEN_FIELDS,
    VAULT_HTTP_TIMEOUT, _check_scoped_read_before_send, remaining, validate_token_fields)
from .external_public_profiles import configured_profiles, _USER_AGENT
from .local_constants import LocalConstants
from .pixiv_read_client import (
    HTTPStatusRejected, PixivReadError, ReadDeadlineExceeded, ResponseLimitExceeded, UnexpectedHTML,
    _read_bounded_body, _JSON_HEADERS, _PeerRateStopped, _READ_DEADLINE,
)
from .request_policy import (
    _SerialGetNotSent, borrowed_app_terminal_429, observe_metadata_auto_rate_stop,
    require_batch_open, serial_get_checkpoint, serial_get_wait,
)

ACCOUNT='https://pixshaft.com/v1/account/nana7mi'
INVALID='https://pixshaft.com/v1/account/nana7mi/invalid'
ONLINE='https://pixshaft.com/v1/account/online'
OAUTH='https://oauth.secure.pixiv.net/auth/token'
SEARCH='https://app-api.pixiv.net/v1/search/illust'
RANKING='https://app-api.pixiv.net/v1/illust/ranking'
DETAIL='https://app-api.pixiv.net/v1/illust/detail'
UGOIRA_METADATA='https://app-api.pixiv.net/v1/ugoira/metadata'
USER_ILLUSTS='https://app-api.pixiv.net/v1/user/illusts'
APP_READ_ROUTES=(SEARCH,RANKING,DETAIL,UGOIRA_METADATA,USER_ILLUSTS)
_VIEWER_APP_ROUTES=(DETAIL,UGOIRA_METADATA,RANKING,USER_ILLUSTS)
_PUBLIC_ILLUST='https://www.pixiv.net/ajax/illust/'
_PUBLIC_ILLUST_ROUTE=re.compile(re.escape(_PUBLIC_ILLUST)+r'[1-9][0-9]{0,19}(?:/pages)?\Z')


def _public_illust_route(url):
    return _PUBLIC_ILLUST_ROUTE.fullmatch(url) is not None


def _allowed_route(url):
    return (url.split('?',1)[0] in (ACCOUNT,INVALID,ONLINE,OAUTH,*APP_READ_ROUTES)
            or _public_illust_route(url))

_BORROWED_GET_INTERVAL = 0.3


class _BorrowedGetPacer:
    def __init__(self):
        self._lock = threading.Lock()
        self._next = None
        self.clock = monotonic
        self.sleep = sleep

    def _poll(self, deadline):
        serial_get_checkpoint()
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise _SerialGetNotSent(ReadDeadlineExceeded())
        return min(remaining, 0.1)

    @contextmanager
    def turn(self, deadline):
        # Keep the turn through dispatch: opening the shared gate or setting
        # up TLS may delay the actual send beyond the initial wait.
        while not self._lock.acquire(timeout=self._poll(deadline)):
            pass
        try:
            while True:
                poll = self._poll(deadline)
                left = 0 if self._next is None else self._next - self.clock()
                if left <= 0:
                    break
                self.sleep(min(left, poll))
            yield
        finally:
            self._lock.release()

    def sent(self):
        self._next = self.clock() + _BORROWED_GET_INTERVAL


_BORROWED_GET_ADMISSION = _BorrowedGetPacer()

def ranking_params(*,mode='day',date=None,offset=0):
    if mode not in ('day','week','month','week_rookie','day_r18','week_r18'):
        raise VaultError('invalid-ranking')
    if type(offset) is not int or not 0<=offset<=30000:raise VaultError('invalid-ranking')
    params={'mode':mode,'filter':'for_ios'}
    if date is not None:
        try:
            if type(date) is not str or len(date)!=8 or not date.isascii() or not date.isdecimal():raise ValueError()
            parsed=datetime.strptime(date,'%Y%m%d')
        except ValueError:raise VaultError('invalid-ranking') from None
        params['date']=parsed.strftime('%Y-%m-%d')
    if offset:params['offset']=offset
    return params

def user_illusts_params(user_id, *, offset=0):
    from .bookmark_remote_adapter import positive_id
    aid = positive_id(user_id)
    if aid is None or type(offset) is not int or not 0 <= offset <= 30000:
        raise VaultError('invalid-author')
    params = {'user_id': aid, 'type': 'illust', 'filter': 'for_ios'}
    if offset:
        params['offset'] = offset
    return params


def app_next_offset(value, route, params, *, after):
    """Read only the next offset. Never send the URL supplied by the server."""
    if value is None or value == '':
        return None
    if type(value) is not str or len(value) > 2048 or not value.isascii() or any(
            ord(char) <= 32 or ord(char) == 127 for char in value):
        raise VaultError('invalid-response')
    try:
        target, separator, query = value.partition('?')
        if target != route or not separator or '#' in query:
            raise ValueError()
        pairs = parse_qsl(query, strict_parsing=True, max_num_fields=len(params) + 1)
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError()
        raw = fields.pop('offset')
        if (not 1 <= len(raw) <= 5 or not raw.isascii() or not raw.isdecimal()
                or raw.startswith('0') or not after < int(raw) <= 30000):
            raise ValueError()
        if any(key not in params or str(params[key]) != val for key, val in fields.items()):
            raise ValueError()
    except (KeyError, ValueError):
        raise VaultError('invalid-response') from None
    return int(raw)


@dataclass(frozen=True,repr=False)
class VaultResponse:
    status: int
    body: dict=field(repr=False)
    headers: dict=field(default_factory=dict,repr=False)

@dataclass(frozen=True,repr=False)
class OAuthProfile:
    ua: str
    os: str
    os_version: str
    version: str
    salt: str
    client_id: str
    client_secret: str

class RateLimited(VaultError):
    def __init__(self,retry_at):super().__init__('rate-limited');self.retry_at=retry_at

def search_params(word,bookmark_min=0,*,sort='popular_desc',r18=False,exclude_ai=False,offset=0,start_date=None,end_date=None):
    if type(word) is not str or not word.strip() or len(word)>1024 or any(ord(c)<32 for c in word):raise VaultError('invalid-search')
    if type(bookmark_min) is not int or bookmark_min<0 or type(offset) is not int or offset<0 or sort not in ('popular_desc','date_desc','date_asc') or type(r18) is not bool or type(exclude_ai) is not bool:raise VaultError('invalid-search')
    # Original app-api route does not send r18: preserve its meaning/behavior.
    params={'word':word,'sort':sort,'search_target':'partial_match_for_tags','bookmark_num_min':bookmark_min,'filter':'for_ios'}
    dates={}
    for key,value in (('start_date',start_date),('end_date',end_date)):
        if value in (None,''):continue
        try:
            if type(value) is not str or len(value)!=10 or datetime.strptime(value,'%Y-%m-%d').strftime('%Y-%m-%d')!=value:raise ValueError()
        except (ValueError,TypeError):raise VaultError('invalid-search-date') from None
        dates[key]=value
    if len(dates)==2 and dates['start_date']>dates['end_date']:raise VaultError('invalid-search-date')
    params.update(dates)
    if exclude_ai:params['search_ai_type']=0
    if offset:params['offset']=offset
    return params


def canonical(payload):return json.dumps(payload,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')

def token_fields(raw):
    if type(raw) is not dict:return {}
    return {k:raw[k] for k in TOKEN_FIELDS if k in raw}

def online_fields(raw):
    result=token_fields(raw)
    if type(raw) is not dict:return result
    if 'scope' in raw:result['scope']=raw['scope']
    if type(raw.get('user')) is dict:result['user']={k:raw['user'][k] for k in ('id','is_premium','name','account') if k in raw['user']}
    return result

def _uid(value):
    try:result=int(value)
    except (ValueError,TypeError):return None
    return result if result>0 and type(value) is not bool else None

def build_online_payload(account_uid,account):
    safe=online_fields(account);user=dict(safe.get('user',{}));uid=_uid(user.get('id')) or _uid(account_uid)
    if uid is None:raise VaultError('account-identity-unavailable')
    user['id']=uid;safe['user']=user
    return {'uid':uid,'account':safe,'premiumAgeMs':0}

def quota_retry_at(body,now,default=None):
    values=[]
    for quota in body.get('quotas',[]) if type(body.get('quotas')) is list else []:
        if type(quota) is not dict:continue
        value=quota.get('resetsAt')
        exhausted=(quota.get('remaining')==0 or
            (type(quota.get('used')) in (int,float) and type(quota.get('max')) in (int,float)
             and quota['used']>=quota['max']))
        if exhausted and type(value) in (int,float) and math.isfinite(value) and value/1000>now:values.append(value/1000)
    return max(values) if values else now+2100 if default is None else default


class _SharedGateStopped(VaultError):
    def __init__(self):
        super().__init__('pixiv-network-stopped')


@dataclass(repr=False)
class _PendingInvalid:
    secret: str
    sending: bool = False


class ShaftTransport:
    def __init__(self,request,*,oauth_profiles=None,local_constants=None,shaft_user_agent='PixivVault',clock=None):
        from .vault_socket_fence import SocketFence
        self._socket_fence=SocketFence()
        self._app_shutdown=threading.Event()
        self._shaft_verification = threading.Event()
        self.request=request;self.shaft_user_agent=shaft_user_agent
        self._oauth_profiles = tuple(oauth_profiles) if oauth_profiles is not None else None
        self._local_constants = local_constants
        self.clock=clock or (lambda:datetime.now().astimezone());self._online=[];self._online_lock=threading.RLock();self._online_generation=0;self._session=threading.local()
        self._pending_invalid={}
        # A rejected app-client pair is not a rejected borrowed account. Keep
        # this ordering hint in this transport/process only, never in the vault.
        self._oauth_profile_lock=threading.RLock();self._oauth_rejected_profiles=set()
        # Real direct Pixiv HTTP cannot operate outside an explicitly sealed
        # Windows-user STOP owner. Synthetic injected callable transport tests
        # remain isolated from production ApplicationServices binding.
        self._pixiv_stop_bound=False
        self._pixiv_shared_stop=None
        self._premium_authorized=None
        self._send_admission=None
        self._process_send_admission=None
        self._borrowed_app_rate_observer=None
        self._html_stop_observer = None
        self._borrowed_app_rate_stopped=threading.Event()
        self._budget=None
        if self._oauth_profiles is not None and (
                not self._oauth_profiles or any(not isinstance(p,OAuthProfile) for p in self._oauth_profiles)):
            raise VaultError('profile-unavailable')
        if self._oauth_profiles is None and local_constants is None:
            raise VaultError('profile-unavailable')

    @cached_property
    def profiles(self):
        if self._oauth_profiles is not None:
            return self._oauth_profiles
        return tuple(OAuthProfile(**profile) for profile in configured_profiles(self._local_constants))

    @property
    def configuration_error(self):
        return 'oauth-profile-unconfigured' if not self.profiles else None

    def _require_profiles(self):
        if not self.profiles:
            raise VaultError('oauth-profile-unconfigured')
        return self.profiles

    def bind_shared_pixiv_stop(self,scope):
        from .managed_network_stop_shared_scope import ManagedUserNetworkStopScope
        if scope is not None and type(scope) is not ManagedUserNetworkStopScope:
            raise VaultError('shared-stop-owner-invalid')
        if scope is not None:scope._check_owner()
        self._pixiv_shared_stop=scope
        self._pixiv_stop_bound=True
    def bind_premium_authorization(self,require_enabled):
        if not callable(require_enabled):raise VaultError('premium-authorization-unavailable')
        self._premium_authorized=require_enabled
    def bind_request_budget(self,reserve):self._budget=reserve
    def bind_send_admission(self,check):self._send_admission=check
    def bind_process_send_admission(self,check):
        if not callable(check):raise ValueError('process send admission is not callable')
        self._process_send_admission=check
    def bind_borrowed_app_rate_stop(self,observe):
        if not callable(observe):raise ValueError('borrowed App stop observation is not callable')
        self._borrowed_app_rate_observer=observe
    def bind_html_stop(self, observe):
        self._html_stop_observer = observe
    def _observe_borrowed_app_rate_stop(self):
        # This callback runs on the parsed status line, while the sealed gate
        # still owns the attempt. It must not wait for body or socket cleanup.
        if self._borrowed_app_rate_observer is not None:self._borrowed_app_rate_observer()
        self._borrowed_app_rate_stopped.set()
        observe_metadata_auto_rate_stop(429)
    def _check_process_send_admission(self):
        try:
            require_batch_open()
        except UnexpectedHTML:
            raise _ScopedReadNotSent('unexpected-html') from None
        if self._borrowed_app_rate_stopped.is_set():
            raise _ScopedReadNotSent('pixiv-network-stopped')
        if self._process_send_admission is not None:
            try:self._process_send_admission()
            except _PeerRateStopped:
                # No HTTP response took place; do not trip durable STOP.
                raise _ScopedReadNotSent('pixiv-network-stopped') from None
    def _check_send_admission(self):
        if self._send_admission is not None:self._send_admission()
        self._check_process_send_admission()
    @contextmanager
    def borrowed_account(self,account):
        previous=getattr(self._session,'account',None);self._session.account=account
        try:yield
        finally:self._session.account=previous
    @property
    def revocation_unverified(self):
        """Read-only, process-local shutdown failure; restart is required."""
        return self._socket_fence.revocation_unverified
    def inspect_network_stop(self):
        """Local observation only: no initialization, clearing, or request."""
        scope=self._pixiv_shared_stop
        if not self._pixiv_stop_bound or scope is None:
            return {'state':'unavailable','status_code':None}
        try:
            scope._check_owner()
            state=scope.gate.snapshot()
        except Exception:
            # Never expose paths, credentials, or arbitrary exception text.
            return {'state':'unavailable','status_code':None}
        return {'state':'stopped' if state.blocked else 'clear',
                'status_code':state.status_code if state.blocked else None}
    def check_premium_probe(self):
        self._check_send_admission()
        if self.revocation_unverified:raise VaultError('socket-shutdown-unverified')
        state=self.inspect_network_stop()['state']
        if state!='clear':
            raise VaultError('pixiv-network-stopped' if state=='stopped' else 'borrow-stop-unverified')

    @contextmanager
    def session_guard(self,valid):
        previous=getattr(self._session,'valid',None);old_epoch=getattr(self._session,'socket_epoch',None)
        epoch=self._socket_fence.snapshot() if old_epoch is None else old_epoch
        self._session.valid=valid;self._session.socket_epoch=epoch
        try:
            self._check_session()
            yield
        finally:self._session.valid=previous;self._session.socket_epoch=old_epoch
    def _check_session(self):
        valid=getattr(self._session,'valid',None)
        if valid is not None and not valid():raise VaultError('stale-session')
        if self.revocation_unverified:raise VaultError('socket-shutdown-unverified')
        epoch=getattr(self._session,'socket_epoch',None)
        if epoch is not None:
            from .vault_socket_fence import SocketFenceError
            try:self._socket_fence.require_healthy(epoch)
            except SocketFenceError:
                if self.revocation_unverified:raise VaultError('socket-shutdown-unverified') from None
                raise VaultError('stale-session') from None
    @contextmanager
    def oauth_send_guard(self,before_send):
        """Local durability callback, invoked only at an OAuth HTTP send."""
        previous=getattr(self._session,'before_oauth_send',None)
        self._session.before_oauth_send=before_send
        try:yield
        finally:self._session.before_oauth_send=previous
    def _before_oauth_send(self,digest):
        callback=getattr(self._session,'before_oauth_send',None)
        if callback is not None:callback(digest)
    @contextmanager
    def oauth_result_guard(self,on_known_result,*,is_rejected=None):
        """Observe a resolved OAuth result before ancillary account work."""
        previous=getattr(self._session,'oauth_result_known',None)
        previous_rejected=getattr(self._session,'oauth_refresh_rejected',None)
        self._session.oauth_result_known=on_known_result
        self._session.oauth_refresh_rejected=is_rejected
        try:yield
        finally:
            self._session.oauth_result_known=previous
            self._session.oauth_refresh_rejected=previous_rejected
    def _oauth_result_known(self,token=None):
        callback=getattr(self._session,'oauth_result_known',None)
        if callback is not None:
            if token is None:callback()
            else:callback(token)
    def _check_borrowed_send(self):
        self._check_session()
        if self._premium_authorized is not None:
            self._premium_authorized()
        self._check_send_admission()

    def _request(self,method,url,headers,body=None,*,reserve=None,oauth_digest=None):
        """Admit Pixiv and Shaft requests through the sealed shared STOP.

        Only a Pixiv response can trip the shared gate. A Shaft challenge
        disables further provider sends on this transport alone.
        """
        from .premium_diagnostic import stage
        route_for_diagnostic = url.split("?", 1)[0]
        stage("payout" if route_for_diagnostic == ACCOUNT else "oauth" if route_for_diagnostic == OAUTH else "search")
        self._check_send_admission()
        if self._premium_authorized is not None:self._premium_authorized()
        elif type(self.request) is UrlopenVaultRequest:raise VaultError('premium-disabled')
        from .managed_network_stop_gate import (
            ManagedNetworkGateBusy, ManagedNetworkGateStorageError,
            ManagedNetworkStopped, STOP_STATUSES,
        )
        self._check_session()
        route=url.split('?',1)[0]
        public_get=_public_illust_route(url)
        borrowed_app=route in APP_READ_ROUTES
        paced_get=public_get or borrowed_app
        direct_pixiv=paced_get or route==OAUTH
        if not _allowed_route(url):
            raise VaultError('destination-rejected')
        if not direct_pixiv and self._shaft_verification.is_set():
            raise VaultError('shaft-verification')
        # These are deterministic local refusals, before any attempt to emit
        # HTTP. A malformed request must not leave an in-flight marker that
        # would permanently poison the user's unrelated Native/CLI GETs.
        if ((paced_get and (method!='GET' or body is not None)) or
                (route==OAUTH and (method!='POST' or type(body) is not bytes))):
            raise VaultError('pixiv-method-rejected')
        if (type(headers) is not dict or
                any(type(k) is not str or k.lower()=='cookie' for k in headers)):
            raise VaultError('cookie-rejected')
        if public_get and any(k.lower()=='authorization' for k in headers):
            raise VaultError('authorization-rejected')
        if (isinstance(self.request,UrlopenVaultRequest) and
                getattr(self._session,'socket_epoch',None) is None):
            raise VaultError('session-required')
        scope=self._pixiv_shared_stop
        owned_wire=isinstance(self.request,UrlopenVaultRequest)
        scoped_deadline=_READ_DEADLINE.get()
        deadline=None
        if paced_get:
            deadline=monotonic()+VAULT_HTTP_TIMEOUT
            if scoped_deadline is not None:
                deadline=min(deadline,scoped_deadline)

        else:
            _check_scoped_read_before_send(scoped_deadline)
        status_seen=None
        status_complete=False
        send_attempted=False
        unverified_reply=False
        oauth_stop_result=False
        borrower_stop_observed=False

        def observe_status(status, *, complete=True):
            nonlocal status_seen, status_complete, unverified_reply, borrower_stop_observed
            from .premium_diagnostic import status_observed
            status_observed(status)
            if borrowed_app and status == 429 and not borrower_stop_observed:
                borrower_stop_observed=True
                self._observe_borrowed_app_rate_stop()
            if status is None:
                # Some response bytes arrived, but no status was parsed.
                unverified_reply = status_seen is None
                return
            if type(status) is int and 100<=status<=599:
                status_seen=status
                status_complete=complete

        def observe_send():
            nonlocal send_attempted
            if not direct_pixiv and self._shaft_verification.is_set():
                raise VaultError('shaft-verification')
            self._check_process_send_admission()
            if self._premium_authorized is not None:self._premium_authorized()
            if paced_get:
                serial_get_checkpoint(deadline)
                _BORROWED_GET_ADMISSION.sent()
            else:
                self._check_send_admission()
                _check_scoped_read_before_send(scoped_deadline)
            if route==OAUTH:self._before_oauth_send(oauth_digest)
            send_attempted=True
            from .premium_diagnostic import send_started
            send_started()

        class _NonfatalCarrier(PixivReadError):
            """A Vault result handled by the separate Vault outcome policy."""
            def __init__(self, vault_error, *, stop_status_unverified=False, cleanup_failed=False):
                self.stop_status_unverified=stop_status_unverified
                self.cleanup_failed=cleanup_failed
                self.original=vault_error
                Exception.__init__(self,'bounded Pixiv response nonfatal')

        admission = serial_get_wait(deadline, self._check_borrowed_send) if paced_get else nullcontext()
        pacing = _BORROWED_GET_ADMISSION.turn(deadline) if paced_get else nullcontext()
        terminal_429 = borrowed_app_terminal_429() if borrowed_app else nullcontext()
        try:
            if not self._pixiv_stop_bound:
                # Standalone fakes still exercise the same borrow pacing.
                if owned_wire:raise VaultError('shared-stop-migration-required')
                with admission, pacing, terminal_429:
                    if reserve is not None:reserve()
                    return self._request_unfenced(method,url,headers,body,
                        observe_status=observe_status,observe_send=observe_send)
            if scope is None:raise VaultError('shared-stop-migration-required')
            with admission, pacing, terminal_429:
                scope._check_owner()
                # Only an already validated allowlisted GET with no body can
                # produce the new before-dispatch read evidence.
                from .managed_network_stop_shared_scope import ManagedUserNetworkStopGate
                gate = scope.gate
                guarded_request = (gate._plain_read_request if paced_get
                                   and method == 'GET' and body is None
                                   and type(gate) is ManagedUserNetworkStopGate else gate.request)
                with guarded_request():
                    try:
                        if reserve is not None:reserve()
                        result=self._request_unfenced(method,url,headers,body,
                            observe_status=observe_status,observe_send=observe_send)
                        if not direct_pixiv:
                            return result
                        if method == 'GET' and not 200 <= result.status <= 599:
                            unverified_reply=True
                            raise VaultError('pixiv-outcome-uncertain')
                        # Report uncertainty to the caller without retaining the
                        # shared intent for a complete temporary failure response.
                        if (owned_wire and route!=OAUTH and send_attempted
                                and (result.status in (408,425) or
                                     500<=result.status<=599)):
                            raise VaultError('pixiv-outcome-uncertain')
                    except VaultError as error:
                        if (not paced_get and scoped_deadline is not None
                                and not send_attempted and not self.revocation_unverified
                                and error.code=='read-deadline'):
                            error=_ScopedReadNotSent(error.code)
                        if not direct_pixiv and error.code == 'shaft-verification':
                            self._shaft_verification.set()
                            # Retire all pending Shaft reports, including any
                            # already claimed by the keeper, without cancelling
                            # other Pixiv sockets on the same transport.
                            self._discard_pending_reports()
                        if direct_pixiv and error.code == 'unexpected-html' and self._html_stop_observer:
                            self._html_stop_observer()
                        if not direct_pixiv and not self.revocation_unverified:
                            raise _NonfatalCarrier(error) from None
                        if direct_pixiv and status_seen in STOP_STATUSES and not (route==OAUTH and status_seen in (400,403)):
                            # Header status always overrides body, timeout and
                            # even cleanup faults, before the durable gate unlock.
                            rejected = HTTPStatusRejected(status_seen)
                            rejected.cleanup_failed = self.revocation_unverified
                            raise rejected from None
                        # Preserve the Vault caller's uncertainty policy: never send
                        # another OAuth profile or repeat this operation when
                        # its result is unknown. A pre-send error retains its
                        # original code and existing retry policy.
                        # A failed socket shutdown/close has *not* proven that
                        # the owner stopped, so keep that uncertainty durable.
                        if self.revocation_unverified:
                            raise _NonfatalCarrier(error, cleanup_failed=True) from None
                        if not send_attempted and isinstance(error, _ScopedReadNotSent):
                            # A local pre-send refusal can settle the shared
                            # admission lease without impersonating HTTP 429.
                            raise _NonfatalCarrier(error) from None
                        if (isinstance(self.request,UrlopenVaultRequest)
                                or method == 'GET'):
                            if (send_attempted
                                    and error.code not in ('stale-session', 'unexpected-html')):
                                error=VaultError('pixiv-outcome-uncertain')
                            shutdown_after_send = (owned_wire and paced_get and send_attempted
                                                   and self._app_shutdown.is_set()
                                                   and (status_seen is None or not status_complete
                                                        or status_seen < 200))
                            unverified = unverified_reply or shutdown_after_send or (
                                status_seen is not None and (not status_complete or status_seen < 200))
                            raise _NonfatalCarrier(error, stop_status_unverified=unverified) from None
                        raise
                    challenge=_is_vault_challenge(result.body)
                    if result.status in STOP_STATUSES and not (route==OAUTH and result.status in (400,403) and not challenge):
                        oauth_stop_result=route==OAUTH
                        raise HTTPStatusRejected(result.status)
                    return result
        except _NonfatalCarrier as carrier:
            raise carrier.original from None
        except _SerialGetNotSent as refusal:
            if isinstance(refusal.error, ReadDeadlineExceeded):
                raise VaultError('read-deadline') from None
            raise refusal.error from None
        except ManagedNetworkGateBusy:
            # A different reader owns the short-lived process/thread GET lock.
            # This is not a latched 401/403/429 and must not be reported as one.
            if not send_attempted:
                from .premium_diagnostic import local_refusal
                local_refusal('pixiv-network-busy')
            raise _SharedGateBusy() from None
        except ManagedNetworkStopped:
            raise _SharedGateStopped() from None
        except HTTPStatusRejected:
            if oauth_stop_result:self._oauth_result_known()
            raise VaultError('pixiv-network-stopped') from None
        except ManagedNetworkGateStorageError:
            raise VaultError('pixiv-network-stopped') from None

    def _request_unfenced(self,method,url,headers,body=None,*,observe_status=None,observe_send):
        def validate():
            self._check_send_admission()
            self._check_session()
        validate()
        if not _allowed_route(url):raise VaultError('destination-rejected')
        if any(k.lower()=='cookie' for k in headers):raise VaultError('cookie-rejected')
        try:
            epoch=getattr(self._session,'socket_epoch',None)
            fenced=getattr(self.request,'fenced_request',None)
            if epoch is not None:
                if not callable(fenced):raise VaultError('transport-fence-unavailable')
                extras=(dict(observe_status=observe_status,observe_send=observe_send)
                        if isinstance(self.request,UrlopenVaultRequest) else {})
                if not isinstance(self.request,UrlopenVaultRequest):observe_send()
                response=fenced(method,url,headers=headers,body=body,timeout=VAULT_HTTP_TIMEOUT,
                    fence=self._socket_fence,epoch=epoch,validate=validate,
                    **extras)
            else:
                if isinstance(self.request,UrlopenVaultRequest):raise VaultError('session-required')
                observe_send()
                response=self.request(method,url,headers=headers,body=body,timeout=VAULT_HTTP_TIMEOUT)
            from .premium_diagnostic import status_observed
            if isinstance(response,VaultResponse):status_observed(response.status)
            if not isinstance(response,VaultResponse) or type(response.body) is not dict:raise ValueError()
            # The native wire has already notified on the status line. The
            # fallback covers a bounded in-process transport result.
            if observe_status is not None and response.status == 429:
                observe_status(429)
            return response
        except (VaultError, HTTPStatusRejected, _SerialGetNotSent):raise
        except Exception:raise VaultError('transport-failed') from None
    def _signed(self,url,payload,secret,*,reserve=None):
        body=canonical(payload)
        return self._request('POST',url,{'X-Shaft-Sign':hmac.new(secret.encode('utf-8'),body,hashlib.sha256).hexdigest(),
            'Content-Type':'application/json','User-Agent':self.shaft_user_agent},body,reserve=reserve)
    def _payout_credential_rejected(self,refresh_token,slot):
        digest=(hashlib.sha256(refresh_token.encode('utf-8')).hexdigest()
                if type(refresh_token) is str else None)
        rejected=getattr(self._session,'oauth_refresh_rejected',None)
        return digest is not None and (
                (slot is not None and digest in slot.get('rejected_refresh_hashes',[]))
                or (rejected is not None and rejected(digest)))
    def _refresh_oauth(self,refresh_token,slot=None,*,single_attempt=False):
        configured = self._require_profiles()
        if self._payout_credential_rejected(refresh_token,slot):
            # Known invalid_grant from this vault, including its other UIDs.
            # Still allow the bounded ACCOUNT re-fetch to supply a new token.
            raise VaultError('refresh-token-rejected')
        digest=hashlib.sha256(refresh_token.encode('utf-8')).hexdigest() if type(refresh_token) is str else None
        with self._oauth_profile_lock:
            if single_attempt:
                profiles=[item for item in enumerate(configured) if item[0] not in self._oauth_rejected_profiles][:1]
            else:
                profiles=sorted(enumerate(configured),key=lambda item:item[0] in self._oauth_rejected_profiles)
        for profile_index,profile in profiles:
            body=urlencode({'grant_type':'refresh_token','refresh_token':refresh_token,'client_id':profile.client_id,
                'client_secret':profile.client_secret,'include_policy':'true'}).encode('ascii')
            try:response=self._request('POST',OAUTH,{'User-Agent':profile.ua,'Content-Type':'application/x-www-form-urlencoded'},body,oauth_digest=digest)
            except VaultError as error:
                # A shared STOP/storage fault after send can surface only
                # while releasing the gate. Do not send the same OAuth
                # refresh through a second profile after that outcome.
                if (single_attempt or isinstance(error, _ScopedReadNotSent)
                        or error.code in ('vault-closing','stale-session','stale-page','read-deadline',
                                          'pixiv-outcome-uncertain','pixiv-network-stopped','unexpected-html',
                                          'oauth-send-fence-failed','oauth-result-fence-failed')):
                    raise
                continue
            error=response.body.get('error');errors=response.body.get('errors')
            system=errors.get('system') if isinstance(errors,dict) else None
            client_codes=[part.get('code') for part in (response.body,error,system) if isinstance(part,dict)]
            if response.status in (400,403) and any(str(code)=='918' for code in client_codes):
                with self._oauth_profile_lock:self._oauth_rejected_profiles.add(profile_index)
            if response.status==400 and 'invalid_grant' in json.dumps(response.body):
                if slot is not None and digest is not None:
                    history=slot.setdefault('rejected_refresh_hashes',[])
                    if digest not in history:history.append(digest)
                self._oauth_result_known()
                raise VaultError('invalid-grant')
            if 200<=response.status<300 and token_fields(response.body).get('access_token'):
                token=token_fields(response.body)
                online=online_fields(response.body)
                premium=online.get('user',{}).get('is_premium')
                if type(premium) is bool:token['is_premium']=premium
                # Reuse the vault's token-field validation before declaring
                # success known. Malformed credential replies stay fenced.
                try:validate_token_fields(token)
                except VaultError:pass
                else:self._oauth_result_known(token)
                if premium is False:raise VaultError('not-premium')
                return token,online
            if isinstance(self.request,UrlopenVaultRequest) and 200<=response.status<300:
                raise VaultError('pixiv-outcome-uncertain')
            # A complete HTTP error reply is a known rejected refresh. Keep only
            # genuinely missing transport outcomes pending across restarts.
            self._oauth_result_known()
        raise VaultError('oauth-failed')
    def fetch_account(self,request_uid,secret,slot,now):
        return self._fetch_account(request_uid,secret,slot,now,single_attempt=False)

    def fetch_probe_account(self,request_uid,secret,slot,now):
        return self._fetch_account(request_uid,secret,slot,now,single_attempt=True)

    def _fetch_account(self,request_uid,secret,slot,now,*,single_attempt):
        self._require_profiles()
        # Match the original product: request a Shaft payout first. Only
        # refresh the credential returned by an expired/short payout below.
        # The service's durable unknown-send fence remains authoritative.
        if not single_attempt:
            try:self._flush_invalid_reports()
            except _SharedGateBusy:raise _FirstPayoutGateBusy() from None
        for attempt in range(1 if single_attempt else 2):
            if slot.get('payout_not_before',0)>now:
                from .premium_diagnostic import local_refusal
                local_refusal('rate-limited')
                raise RateLimited(slot['payout_not_before'])
            reserve=(lambda:self._budget('payout',request_uid)) if self._budget is not None else None
            try:
                response=self._signed(ACCOUNT,{'uid':request_uid},secret,reserve=reserve)
            except _SharedGateBusy:
                if attempt==0:
                    raise _FirstPayoutGateBusy() from None
                raise
            if response.status==429:raise RateLimited(quota_retry_at(response.body,now))
            if response.status in (400,401,403):raise VaultError('payout-auth-rejected')
            if not 200<=response.status<300:raise VaultError('payout-failed')
            body=response.body;account=body.get('account',{});token=token_fields(account)
            slot['payout_not_before']=quota_retry_at(body,now,default=0)
            expiry=body.get('expiresAt');expiry=expiry if type(expiry) in (int,float) and math.isfinite(expiry) else None
            if expiry is None:
                duration=token.get('expires_in')
                if type(duration) in (int,float) and math.isfinite(duration) and duration>0:expiry=(now+duration)*1000
            left=None if expiry is None else expiry/1000-now
            threshold=300 if single_attempt else max(300,remaining(slot,now) or 0)
            # Top-level uid is the requester; never report it as the borrower.
            user=account.get('user') if type(account) is dict else None
            borrowed_uid=_uid(user.get('id')) if type(user) is dict else None
            premium=user.get('is_premium') if type(user) is dict else None
            if premium is False:raise VaultError('not-premium')
            if type(premium) is bool:token['is_premium']=premium
            refresh=account.get('refresh_token') if type(account) is dict else None
            if self._payout_credential_rejected(refresh,slot):
                continue
            needs_evidence=single_attempt and premium is not True and bool(refresh)
            if body.get('expired') or (left is not None and left<=threshold) or needs_evidence:
                if not refresh or slot.get('require_fresh_payout'):
                    if not attempt:continue
                    raise VaultError('expired-payout')
                try:
                    token,online=(self._refresh_oauth(refresh,slot,single_attempt=True) if single_attempt
                                  else self._refresh_oauth(refresh,slot))
                except VaultError as error:
                    if (isinstance(error, _ScopedReadNotSent)
                            or error.code in ('vault-closing','stale-session','stale-page','read-deadline',
                                              'pixiv-outcome-uncertain','pixiv-network-stopped','unexpected-html',
                                              'oauth-send-fence-failed','oauth-result-fence-failed',
                                              'rejected-history-unavailable')):
                        raise
                    if error.code=='not-premium':raise
                    if error.code=='invalid-grant':
                        self._report_invalid(secret,borrowed_uid,refresh,slot,now,defer=single_attempt)
                    if single_attempt:raise
                    if not attempt:continue
                    raise VaultError('expired-payout') from None
                duration=token.get('expires_in')
                expiry=(now+duration)*1000 if type(duration) in (int,float) and math.isfinite(duration) and duration>0 else None
                borrowed_uid=_uid(online.get('user',{}).get('id')) or borrowed_uid
                if borrowed_uid is not None:
                    self.queue_online(secret,borrowed_uid,online,now)
                    if not single_attempt:
                        try:
                            self.online_tick(now)
                        except _ScopedReadNotSent:
                            # Its optional report can wait for the keeper.
                            pass
            if not token.get('access_token'):raise VaultError('invalid-payout')
            token.update(token_expires_at_ms=expiry,account_uid=borrowed_uid,payout_not_before=slot['payout_not_before'])
            return token
        raise VaultError('expired-payout')
    def _report_invalid(self,secret,account_uid,refresh,slot,now,*,defer=False):
        if _uid(account_uid) is None:return
        digest=hashlib.sha256(refresh.encode('utf-8')).hexdigest()
        if digest==slot.get('reported_refresh_hash') or slot.get('backoff_until',0)>now:return
        key=account_uid,digest
        with self._online_lock:
            if key in self._pending_invalid:return
            if defer:
                self._pending_invalid[key]=_PendingInvalid(secret)
                return
            generation=self._online_generation
        try:self._signed(INVALID,{'uid':account_uid,'refreshTokenHash':digest},secret)
        except (_SharedGateBusy, _ScopedReadNotSent):
            with self._online_lock:
                if generation==self._online_generation:
                    self._pending_invalid.setdefault(key,_PendingInvalid(secret))
            raise
        except VaultError as error:
            if error.code in ('stale-session','pixiv-outcome-uncertain','pixiv-network-stopped','shaft-verification',
                              'pixiv-network-busy','shared-stop-migration-required'):raise
        slot['reported_refresh_hash']=digest

    def _flush_invalid_reports(self):
        with self._online_lock:
            pending=list(self._pending_invalid.items())
        for key,task in pending:
            with self._online_lock:
                if self._pending_invalid.get(key) is not task or task.sending:continue
                task.sending=True
            previous=getattr(self._session,'valid',None)

            def current_task():
                if previous is not None and not previous():return False
                with self._online_lock:return self._pending_invalid.get(key) is task

            retry=False
            try:
                account_uid,digest=key
                with self.session_guard(current_task):
                    self._signed(INVALID,{'uid':account_uid,'refreshTokenHash':digest},task.secret)
            except (_SharedGateBusy,_SharedGateStopped,_ScopedReadNotSent):
                retry=True
                raise
            except VaultError as error:
                if error.code in ('stale-session','pixiv-outcome-uncertain','pixiv-network-stopped',
                                  'shared-stop-migration-required','socket-shutdown-unverified'):raise
            finally:
                # Only a proven admission refusal is safe to retry.
                with self._online_lock:
                    if self._pending_invalid.get(key) is task:
                        if retry:task.sending=False
                        else:del self._pending_invalid[key]

    def queue_online(self,secret,uid,account,now):
        with self._online_lock:
            if self._shaft_verification.is_set():return
            generation=self._online_generation
        self._check_session()
        try:payload=build_online_payload(uid,account)
        except VaultError:return
        if not payload['account'].get('access_token') or not payload['account'].get('refresh_token'):return
        with self._online_lock:
            if generation!=self._online_generation:raise VaultError('stale-session')
            self._online.append({'secret':secret,'payload':payload,'due':now,'attempt':0,'waited':0,'generation':generation})
    def note_app_shutdown(self):
        # Session lock/sign-out and ordinary deadlines are not app shutdown.
        self._app_shutdown.set()

    def _discard_pending_reports(self):
        with self._online_lock:
            self._online_generation+=1;self._online.clear();self._pending_invalid.clear()

    def clear_pending(self):
        self._discard_pending_reports()
        from .vault_socket_fence import SocketFenceError
        try:self._socket_fence.invalidate()
        except SocketFenceError:raise VaultError('socket-shutdown-unverified') from None
    def online_tick(self,now):
        # Claim a batch under the lock, then release it during network I/O.
        # Lock/close invalidates the generation and suppresses late retries.
        with self._online_lock:
            if self.revocation_unverified:
                self._online_generation+=1;self._online.clear();self._pending_invalid.clear()
                return 900
        invalid_wait=900
        try:self._flush_invalid_reports()
        except _SharedGateBusy:invalid_wait=1
        except _SharedGateStopped:pass
        with self._online_lock:
            pending=self._online;self._online=[]
        for task in pending:
            with self._online_lock:
                if task['generation']!=self._online_generation:continue
                if task['due']>now:
                    self._online.append(task);continue
            task['attempt']+=1;delay=None;retry=False
            try:
                previous=getattr(self._session,'valid',None)
                def current_task():
                    if previous is not None and not previous():return False
                    with self._online_lock:return task['generation']==self._online_generation
                with self.session_guard(current_task):
                    response=self._signed(ONLINE,task['payload'],task['secret'])
                status=response.status
                if 200<=status<300:continue
                if status==429:
                    quotas=response.body.get('quotas',[]);quotas=quotas if type(quotas) is list else []
                    exhausted=[q for q in quotas if type(q) is dict and (q.get('remaining')==0 or (type(q.get('used')) in (int,float) and type(q.get('max')) in (int,float) and q['used']>=q['max']))]
                    if any(q.get('scope') in ('uid_5h','uid_weekly') for q in exhausted):continue
                    seconds=[]
                    header=response.headers.get('Retry-After',response.headers.get('retry-after'))
                    try:seconds.append(float(int(str(header).strip())))
                    except (ValueError,TypeError):pass
                    server=response.body.get('serverTime');base=server/1000 if type(server) in (int,float) and math.isfinite(server) and server>0 else now
                    resets=[q['resetsAt']/1000-base for q in exhausted if type(q.get('resetsAt')) in (int,float) and math.isfinite(q['resetsAt'])]
                    if resets:seconds.append(min(resets))
                    delay=max(seconds) if seconds else None
                    if delay is None or not 0<delay<=60 or task['waited']+delay>120:continue
                    task['waited']+=delay;retry=True
                else:retry=status in (408,425) or status>=500
            except VaultError as error:
                if error.code=='vault-closing':return 900
                cancelled = isinstance(error, _ScopedReadNotSent)
                if cancelled or error.code in ('pixiv-network-busy','pixiv-network-stopped','shared-stop-migration-required'):
                    # No HTTP attempt took place. Keep the pending report and
                    # the original retry budget for a later admitted send.
                    task['attempt']-=1
                    task['due']=now+(30 if cancelled or error.code=='pixiv-network-busy' else 900)
                    with self._online_lock:
                        if task['generation']==self._online_generation and not self.revocation_unverified:
                            self._online.append(task)
                    continue
                retry=True
            if retry and task['attempt']<5:
                task['due']=now+(delay if delay is not None else (30,60,120,240,480)[task['attempt']-1])
                with self._online_lock:
                    if task['generation']==self._online_generation and not self.revocation_unverified:
                        self._online.append(task)
        with self._online_lock:
            return min(invalid_wait,min((max(0,t['due']-now) for t in self._online),default=900))
    def search(self,access_token,params):
        return self._app_read(SEARCH,access_token,params)
    def ranking(self,access_token,*,mode='day',date=None,offset=0):
        return self._app_read(RANKING,access_token,ranking_params(mode=mode,date=date,offset=offset))
    def user_illusts(self, access_token, *, user_id, offset=0):
        return self._app_read(USER_ILLUSTS, access_token, user_illusts_params(user_id, offset=offset))

    def illust_detail(self,access_token,*,illust_id):
        return self._app_read(DETAIL,access_token,{'illust_id':illust_id})

    def ugoira_metadata(self,access_token,*,illust_id):
        return self._app_read(UGOIRA_METADATA,access_token,{'illust_id':illust_id})

    def public_illust(self,work_id,*,pages=False):
        from .managed_network_stop_gate import STOP_STATUSES
        url=_PUBLIC_ILLUST+work_id+('/pages' if pages else '')
        response=self._request('GET',url,dict(_JSON_HEADERS))
        if response.status in STOP_STATUSES:
            raise VaultError('pixiv-network-stopped')
        if response.status in (400,404):
            raise VaultError('public-illust-unavailable')
        if not 200<=response.status<300:
            raise VaultError('public-illust-failed')
        packet = response.body
        if type(packet) is dict and packet.get('error') is True:
            raise VaultError('public-illust-unavailable')
        # The Web reader also accepts a successful envelope without an
        # error flag. Never coerce strings or containers to a boolean.
        if (type(packet) is not dict or 'body' not in packet
                or packet.get('error', False) is not False):
            raise VaultError('invalid-response')
        return packet['body']

    def _app_read(self,route,access_token,params):
        if route not in APP_READ_ROUTES:raise VaultError('destination-rejected')
        self._check_process_send_admission()
        profile=self._require_profiles()[0]
        if self._budget is not None:self._budget('borrow',getattr(self._session,'account',None) or 'account:unknown')
        stamp=self.clock().isoformat(timespec='seconds')
        headers={'User-Agent':profile.ua,'app-os':profile.os,'app-os-version':profile.os_version,'app-version':profile.version,
            'accept-language':'ja','x-client-time':stamp,'x-client-hash':hashlib.md5((stamp+profile.salt).encode('utf-8')).hexdigest(),
            'Authorization':'Bearer '+access_token}
        response=self._request('GET',route+'?'+urlencode(params),headers)
        if response.status in (401,403,429):raise VaultError('pixiv-network-stopped')
        if response.status==400 and 'invalid_grant' in json.dumps(response.body):raise VaultError('invalid-grant')
        if route==DETAIL and response.status==400:raise VaultError('viewer-read-bad-request')
        if route==DETAIL and response.status==404:raise VaultError('viewer-work-unavailable')
        if response.status in (400,404):raise VaultError('premium-read-rejected')
        if not 200<=response.status<300:raise VaultError('search-failed')
        return response.body


def _is_vault_challenge(body):
    body_text = json.dumps(body).lower()
    return any(word in body_text for word in ('captcha', 'challenge', 'login_required', 'login required'))


class UrlopenVaultRequest:
    """Direct HTTPS only, with a registered raw-socket duplicate before TLS."""
    def fenced_request(self,method,url,*,headers,body,timeout,fence,epoch,validate,
                       observe_status=None,observe_send=None):
        import socket, ssl
        from .managed_network_stop_gate import STOP_STATUSES
        from .owned_https import (
            ObservedHTTPSConnection, connect_candidates, status_line_unverified,
        )
        from .vault_socket_fence import SocketFenceError
        parsed=urlsplit(url)
        route=url.split('?',1)[0]
        if (parsed.scheme!='https' or parsed.username or parsed.password or parsed.port
                or parsed.fragment or not _allowed_route(url)):
            raise VaultError('destination-rejected')
        if any(k.lower()=='cookie' for k in headers):raise VaultError('cookie-rejected')
        public_get=_public_illust_route(url)
        if (public_get or route in APP_READ_ROUTES) and (method!='GET' or body is not None):
            raise VaultError('pixiv-method-rejected')
        if public_get and any(k.lower()=='authorization' for k in headers):
            raise VaultError('authorization-rejected')
        deadline=_READ_DEADLINE.get()
        limit_socket_timeout=public_get or route in _VIEWER_APP_ROUTES or deadline is not None

        def remaining():
            if deadline is None:
                return timeout
            left=deadline-monotonic()
            if left<=0:
                raise ReadDeadlineExceeded()
            return min(timeout,left)

        validate()
        host=parsed.hostname
        if not host:raise VaultError('destination-rejected')
        raw=None;registration=None;connection=None;response=None
        def cleanup_owned(conn, sock, reg, http_response=None):
            # Keep the entry visible until every request-owned alias closes.
            # An unsuccessful close is not proof that the owner has stopped:
            # retain its registered shutdown duplicate for subsequent lock.
            with fence.cleanup():
                close_error=None
                # HTTPResponse may retain fp and a separate socket alias even
                # after HTTPSConnection.close(), including on bounded-read
                # rejection. Close it while the fence still owns its duplicate.
                for owned in (http_response,conn,sock):
                    if owned is None:continue
                    try:owned.close()
                    except BaseException as error:
                        if close_error is None:close_error=error
                if close_error is not None:
                    fence.mark_close_unverified(close_error,registration=reg)
                    raise close_error
                if reg is not None:
                    try:reg.__exit__(None,None,None)
                    except BaseException as error:
                        fence.mark_close_unverified(error)
                        raise
        try:
            # Register each socket before connect or TLS. A failed address is
            # closed and unregistered before trying the next; an invalidated
            # epoch prevents any subsequent candidate from connecting.
            fence.require_healthy(epoch)
            addresses=socket.getaddrinfo(host,443,0,socket.SOCK_STREAM)
            last_error=None
            for (family,kind,proto,_,address),cap in connect_candidates(addresses):
                validate()
                fence.require_healthy(epoch)
                candidate_socket=socket.socket(family,kind,proto)
                candidate_registration=None
                try:
                    candidate_socket.settimeout(min(remaining(),cap))
                    candidate=fence.register(candidate_socket,epoch)
                    candidate.__enter__();candidate_registration=candidate
                    validate()
                    candidate_socket.connect(address)
                except OSError as error:
                    last_error=error
                    cleanup_owned(None,candidate_socket,candidate_registration)
                    continue
                except BaseException:
                    cleanup_owned(None,candidate_socket,candidate_registration)
                    raise
                raw=candidate_socket;registration=candidate_registration;break
            if raw is None:raise last_error or OSError('address unavailable')
            fence.activate(raw,epoch)
            validate()
            tls=ssl.create_default_context()
            # Only OAuth 403 needs body evidence; an App 429 always stops.
            # Shaft account-provider responses carry no Pixiv STOP semantics.
            def observe_header(status, *, complete):
                if observe_status is not None and (complete or status in STOP_STATUSES):
                    observe_status(status, complete=complete)

            owner = SimpleNamespace(response_started=False, remaining=remaining,
                                    _http_status_observer=observe_header)
            if route in APP_READ_ROUTES:
                def before_evidence(status, *, complete):
                    if status == 429:
                        observe_header(status, complete=complete)
                owner._before_stop_evidence = before_evidence
            deferred_stop = 403 if route == OAUTH else None
            connection_is_pixiv = public_get or route in (OAUTH, *APP_READ_ROUTES)
            connection = ObservedHTTPSConnection(
                host, 443, timeout=remaining(), context=tls, owner=owner,
                pixiv_stop=connection_is_pixiv, deferred_stop=deferred_stop)
            # Restore the normal TLS timeout even without a scoped read deadline.
            raw.settimeout(remaining())
            connection.sock=tls.wrap_socket(raw,server_hostname=host)
            raw=None  # SSLSocket owns the original handle; the fence owns its duplicate.
            if limit_socket_timeout:
                connection.sock.settimeout(remaining())
            connection.auto_open=0  # no reconnect or unregistered second socket
            path=parsed.path or '/'
            if parsed.query:path+='?'+parsed.query
            if observe_send is not None:observe_send()
            connection.request(method,path,body=body,headers=headers)
            try:
                response=connection.getresponse()
            except Exception:
                if status_line_unverified(owner) and observe_status is not None:
                    observe_status(None, complete=False)
                raise
            if method == 'GET' and not 200 <= response.status <= 599:
                raise VaultError('pixiv-outcome-uncertain')
            expected = 'json' if connection_is_pixiv else 'shaft'
            if connection_is_pixiv and response.status in STOP_STATUSES and response.status != deferred_stop:
                expected = None
            try:
                payload = _read_bounded_body(
                    response, getattr(response, 'headers', {}), None, 2*1024*1024,
                    deadline if deadline is not None else float('inf'), None,
                    status=response.status, expected=expected)
            except UnexpectedHTML:
                raise VaultError('unexpected-html') from None
            except ResponseLimitExceeded:
                raise VaultError('response-too-large') from None
            decoded=json.loads(payload.decode('utf-8'))
            if type(decoded) is not dict:raise VaultError('invalid-response')
            if response.status == deferred_stop:
                response.resolve_stop_body(decoded, _is_vault_challenge)
            return VaultResponse(response.status,decoded,dict(response.getheaders()))
        except ReadDeadlineExceeded:raise VaultError('read-deadline') from None
        except SocketFenceError:raise VaultError('stale-session') from None
        except (VaultError, HTTPStatusRejected, _SerialGetNotSent):raise
        except Exception:
            # Invalidation may shut down the registered socket while
            # getresponse() is pending. Preserve the stale-session signal
            # so OAuth never advances to another profile after a lock/close.
            if fence.snapshot()!=epoch:
                raise VaultError('stale-session') from None
            raise VaultError('transport-failed') from None
        finally:
            cleanup_owned(connection,raw,registration,response)


def default_transport(local_constants=None):
    """Dedicated bounded transport using the installation's client profiles."""
    settings = local_constants if local_constants is not None else LocalConstants()
    return ShaftTransport(UrlopenVaultRequest(),local_constants=settings,shaft_user_agent=_USER_AGENT)
