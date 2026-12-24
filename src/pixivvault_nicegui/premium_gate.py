"""Local activation permission, separate from token custody and Pixiv identity."""
import base64
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import hmac
import json
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

from .external_vault import VaultError, VAULT_INTEGRITY_ERRORS
from .external_vault_autounlock import _dpapi
from .managed_downloads import _safe_path,_read_bounded,_write,_fsync_dir
from .fs_paths import native_io_path
from .local_constants import LocalConstants
from .premium_gate_verifier import load_verifier

class PremiumGateError(VaultError):pass

ATTEMPT_STATE_UNAVAILABLE = 'premium-attempt-state-unavailable'


class PremiumDisableUnconfirmed(PremiumGateError):
    def __init__(self, *, settings_saved):
        super().__init__('premium-disconnect-unconfirmed')
        self.settings_saved = settings_saved


class PremiumAuthorization:
    def __init__(self,vault,*,protect=None,clock=time.time,verifier=None,local_constants=None,diagnostic_root=None):
        self.vault=vault;self.root=vault.root;self.protect=protect or _dpapi;self.clock=clock
        self.diagnostic_root=Path(diagnostic_root) if diagnostic_root is not None else None
        self._verifier=(verifier if verifier is not None else
                        load_verifier(local_constants if local_constants is not None else LocalConstants()))
        self._binding=hashlib.sha256(b'PV-premium-gate-v1\0'+str(self.root).casefold().encode()).digest()
        self._verifier_id=(hashlib.sha256(self._verifier[0]+self._verifier[1]).hexdigest()
                           if self._verifier is not None else None)
        self._lock=threading.RLock();self._enabled=False;self._remembered=False
        self._pending=False;self._material=None;self._closed=False;self._error=None
        self._prompting=False;self._epoch=0
        self._verifying=False
        self._verification_epoch=ContextVar('premium_verification_epoch', default=None)
        if os.environ.get('PIXIVVAULT_PREMIUM_STARTUP', '').strip().lower() not in ('off', '0'):
            self._restore()
    def _path(self,name):
        p=self.root/('premium-'+name);_safe_path(p,file=True);return p
    def _atomic(self,name,data):
        self.vault._ensure_writable(self.vault._revision)
        self._replace_gate_record(name, data)
    def _replace_gate_record(self,name,data):
        p=self._path(name);temporary=self.root/('premium-next-'+uuid4().hex)
        _write(temporary,data)
        try:os.replace(native_io_path(temporary),native_io_path(p));_fsync_dir(self.root)
        finally:
            if native_io_path(temporary).exists():native_io_path(temporary).unlink()
    def _write_protected(self,name,body,*,write=None):
        raw=json.dumps(body,separators=(',',':')).encode()
        sealed=self.protect(raw,self._binding)
        (write or self._atomic)(name,sealed)
        if self._read_protected(name)!=body:raise PremiumGateError('premium-save-unconfirmed')
    def _read_protected(self,name):
        p=self._path(name)
        if not native_io_path(p).exists():return None
        raw=self.protect(_read_bounded(p,32768),self._binding,decrypt=True)
        result=json.loads(raw)
        if type(result) is not dict:raise PremiumGateError('premium-record-invalid')
        return result
    def _restore(self):
        try:
            fence=self._path('activation-state')
            try:
                state=_read_bounded(fence,16)
            except FileNotFoundError:
                # A missing activation record is not authorization to modify files.
                return
            if state != b'on\n':
                return
            if self._configuration_error() is not None:return
            proof=self._read_protected('activation.dpapi')
            if proof!={'purpose':'pv-premium-permission-v1','verifier':self._verifier_id,'enabled':True}:return
            self._enabled=self._remembered=True
            try:
                self._load_material()
                self.restore_vault()
            except VaultError as error:
                if error.code in ('unlock-failed','premium-material-invalid'):
                    self._invalidate_saved_material('premium-material-stale')
                elif error.code in VAULT_INTEGRITY_ERRORS:
                    self.revoke_for_integrity_failure(error.code)
                else:raise
        except VaultError as error:
            self._enabled=self._remembered=False
            self._error=(error.code if error.code in VAULT_INTEGRITY_ERRORS or error.code=='premium-recovery-failed'
                         else 'premium-restore-unconfirmed')
        except Exception:
            self._enabled=self._remembered=False;self._error='premium-restore-unconfirmed'
    def _attempts(self):
        try:
            p=self._path('attempts.json')
            if not native_io_path(p).exists():return dict(failures=0,next_at=0)
            state=json.loads(_read_bounded(p,2048))
            if (set(state)!={'failures','next_at'} or type(state['failures']) is not int or not 0<=state['failures']<=1000
                    or type(state['next_at']) not in (float,int) or not 0<=state['next_at']<1e12):raise ValueError()
            return state
        except Exception:raise PremiumGateError(ATTEMPT_STATE_UNAVAILABLE) from None
    def status(self):
        with self._lock:
            configuration_error=self._configuration_error()
            attempt_error=None
            wait=0
            if configuration_error is None:
                try:wait=max(0,self._attempts()['next_at']-self.clock())
                except PremiumGateError as error:attempt_error=error.code
            return dict(enabled=self._enabled and not self._closed,remembered=self._remembered,
                verifying=self._verifying,
                pending=self._pending,retry_after=wait,error=attempt_error or self._error or configuration_error)
    def _configuration_error(self):
        if self._verifier is None:return 'premium-verifier-unconfigured'
        return getattr(self.vault, 'configuration_error', None)
    def require_enabled(self):
        with self._lock:
            if self._closed:raise PremiumGateError('premium-disabled')
            if not self._enabled:raise PremiumGateError(self._configuration_error() or 'premium-disabled')
    def require_verification(self):
        with self._lock:
            if (self._closed or not self._verifying
                    or self._verification_epoch.get()!=self._epoch):
                raise PremiumGateError('stale-session')

    def require_borrow_authorized(self):
        if self._verification_epoch.get() is None:
            self.require_enabled()
        else:
            self.require_verification()

    @contextmanager
    def verification_scope(self, expected_epoch):
        with self._lock:
            if (self._closed or self._enabled or not self._prompting or not self._pending
                    or self._verifying or expected_epoch!=self._epoch):
                raise PremiumGateError('stale-session')
            self._verifying=True
        token=self._verification_epoch.set(expected_epoch)
        try:
            yield
        finally:
            self._verification_epoch.reset(token)
            with self._lock:
                self._verifying=False
                if not self._enabled and expected_epoch==self._epoch:
                    self._discard_prompt_material()

    def _discard_prompt_material(self, *, revoke_auto_unlock=False):
        self._material=None
        self._pending=False
        if not revoke_auto_unlock or not self.vault.status()['initialized']:
            self.vault.lock()
            return
        try:
            self.vault.lock_explicitly()
        except VaultError as error:
            # The borrowed permission was revoked independently. Keep the
            # vault's own warning when damaged metadata prevents legacy revocation.
            if error.code != 'autounlock-revoke-failed':
                raise

    def cancel_prompt(self, expected_epoch):
        with self._lock:
            if expected_epoch!=self._epoch or not self._prompting or self._enabled:return
            self._epoch+=1
            if self._pending or self._verifying:self._discard_prompt_material()

    def verify_activation(self, expected_epoch, remember, uid_text, secret, *, uid_path=None):
        from .external_vault import _check_scoped_read_before_send
        from .premium_read import _require_known_vault
        from .pixiv_read_client import _READ_DEADLINE, read_deadline_scope
        from .premium_uid_file import apply_uid_file
        from .premium_diagnostic import observation, classify, record, stage

        with observation() as diagnostic:
            handled = False
            try:
                with self.verification_scope(expected_epoch), read_deadline_scope(time.monotonic()+15):
                    try:
                        with self._lock:
                            self.require_verification()
                            if not self.vault.status()['initialized']:
                                self.initialize_vault(uid_text, secret)
                            else:
                                if not self.restore_vault():
                                    raise VaultError('premium-legacy-unlock-required')
                                status=self.vault.status()
                                if status['oauth_review_required']:
                                    raise VaultError('oauth-review-required')
                                _require_known_vault(status)
                                if uid_path:
                                    if apply_uid_file(self.vault, uid_path) in ('failed', 'locked', 'pending'):
                                        raise VaultError('vault-io-error')
                                elif secret or (uid_text and uid_text != '\n'.join(map(str, self.vault.registered_uids()))):
                                    self.vault.update_config(secret_key=secret, uid_text=uid_text)
                        stage("probe")
                        self.vault.probe_premium_search()
                        _check_scoped_read_before_send(_READ_DEADLINE.get())
                        stage("commit")
                        self.commit_enable(remember, expected_epoch=expected_epoch)
                    except VaultError as error:
                        handled = True
                        error.premium_diagnostic = classify(diagnostic, error.code)
                        # Revoke first: diagnostic I/O must not leave a window in
                        # which a cancel moves the epoch and skips the revocation.
                        try:
                            if error.code in VAULT_INTEGRITY_ERRORS:
                                with self._lock:
                                    if expected_epoch == self._epoch:
                                        self.revoke_for_integrity_failure(error.code)
                        finally:
                            record(self.diagnostic_root, self.root, error.code, diagnostic)
                        raise
                    except Exception:
                        handled = True
                        record(self.diagnostic_root, self.root, "other-error", diagnostic)
                        raise
            except Exception as error:
                if not handled:
                    code = error.code if isinstance(error, VaultError) else "other-error"
                    record(self.diagnostic_root, self.root, code, diagnostic)
                raise

    def commit_enable(self, remember, *, expected_epoch):
        with self._lock:
            self.require_verification()
            self.confirm(remember, expected_epoch=expected_epoch)

    def has_saved_material(self):
        with self._lock:
            return native_io_path(self._path('material.dpapi')).is_file()

    def prepare_saved_material(self, *, expected_epoch):
        with self._lock:
            if (self._closed or self._enabled or not self._prompting
                    or expected_epoch!=self._epoch):
                raise PremiumGateError('stale-session')
            if not self.has_saved_material():return False
            try:
                self._load_material()
                if self._material is None or not self.vault.status()['initialized']:
                    raise PremiumGateError('premium-material-invalid')
                self._restore_key()
            except VaultError as error:
                if error.code in ('premium-material-invalid','unlock-failed'):
                    self._invalidate_saved_material('premium-material-stale')
                    return False
                if error.code in VAULT_INTEGRITY_ERRORS:self.revoke_for_integrity_failure(error.code)
                raise
            self._error=None
            self._pending=True
            return True

    def _invalidate_saved_material(self, code, *, integrity=False):
        self._enabled=self._remembered=False
        self._error=code
        try:
            if integrity:
                with self.vault._authorization_revocation():
                    self._revoke_saved_records(write=self._replace_gate_record)
            else:
                self._revoke_saved_records()
        finally:
            self._discard_prompt_material(revoke_auto_unlock=integrity)

    def _revoke_saved_records(self, *, write=None):
        try:
            self._persist_off(write=write)
        finally:
            self._remove_material(owner_held=write is not None)

    def revoke_for_integrity_failure(self, code):
        """Fence the current prompt and revoke saved authorization for a damaged vault."""
        if code not in VAULT_INTEGRITY_ERRORS and code != 'premium-recovery-failed':
            raise ValueError('integrity failure code required')
        with self._lock:
            self._epoch += 1
            self._invalidate_saved_material(code, integrity=True)

    def clear_saved_material(self):
        with self._lock:
            if self._closed or self._prompting or self._verifying:
                raise PremiumGateError('busy')
            if self._enabled and self._remembered:
                self._remembered=False
                try:self._persist_off()
                finally:self._remove_material()
            else:self._remove_material()
    def begin_prompt(self):
        with self._lock:
            if self._closed or self._enabled or self._prompting or self._verifying:return None
            self._prompting=True;return self._epoch
    def end_prompt(self):
        with self._lock:
            self._prompting=False
            if self._pending and not self._enabled:self._discard_prompt_material()
            self._pending=False
    def authenticate(self,password,*,expected_epoch=None):
        """Only a boolean outcome escapes; plaintext is neither stored nor logged."""
        with self._lock:
            if self._closed:raise PremiumGateError('premium-disabled')
            if expected_epoch is not None and expected_epoch!=self._epoch:raise PremiumGateError('stale-session')
            self._pending=False
            configuration_error=self._configuration_error()
            if configuration_error:raise PremiumGateError(configuration_error)
            state=self._attempts();now=self.clock()
            if state['next_at']>now:raise PremiumGateError('premium-password-wait')
            salt,expected,rounds=self._verifier
            candidate=hashlib.pbkdf2_hmac('sha256',str(password).encode('utf-8'),salt,rounds)
            if not hmac.compare_digest(candidate,expected):
                count=min(1000,state['failures']+1)
                self._atomic('attempts.json',json.dumps(dict(failures=count,next_at=now+min(900,2**min(count-1,10)))).encode())
                raise PremiumGateError('premium-password-rejected')
            self._atomic('attempts.json',b'{"failures":0,"next_at":0}')
            self._pending=False;self._error=None
            try:
                self._load_material()
                if self.vault.status()['open']:
                    self._capture_material()
                elif self.vault.status()['initialized']:
                    if self._material is not None:
                        try:self._restore_key()
                        except VaultError as error:
                            if error.code!='unlock-failed':raise
                            self._material=None
                    if self._material is None:
                        try:self.vault.unlock(password)
                        except VaultError as error:
                            if error.code!='unlock-failed':raise
                            # Only a password mismatch permits the separate
                            # legacy maintenance flow. Corruption cannot enable borrowing.
                            self._error='premium-legacy-unlock-required'
                        else:self._capture_material()
                elif self._material is None:
                    if not self.vault.crypto.available:raise PremiumGateError('crypto-unavailable')
                    salt=os.urandom(16);verify,key=self.vault.crypto.derive(password,salt)
                    self._material=dict(salt=base64.b64encode(salt).decode(),verify=base64.b64encode(verify).decode(),key=base64.b64encode(key).decode())
            except VaultError as error:
                if error.code in VAULT_INTEGRITY_ERRORS:
                    self.revoke_for_integrity_failure(error.code)
                raise
            if self._error=='premium-legacy-unlock-required':
                # Not yet fully verified: keep the earlier failure count so that
                # wrong vault passwords in unlock_legacy keep escalating.
                self._atomic('attempts.json',json.dumps(dict(failures=state['failures'],next_at=0)).encode())
            elif not self._prompting:
                self._resolve_pending()
            # Password is only a transient parameter; keep derived material.
            self._pending=True
            return True
    def unlock_legacy(self,vault_password,*,expected_epoch=None):
        """Second step when the vault password differs from the activation one.

        Only valid after authenticate() reported premium-legacy-unlock-required.
        A wrong vault password shares the activation backoff; no plaintext is kept.
        """
        with self._lock:
            if self._closed:raise PremiumGateError('premium-disabled')
            if expected_epoch is not None and expected_epoch!=self._epoch:raise PremiumGateError('stale-session')
            if not self._pending or self._error!='premium-legacy-unlock-required':
                raise PremiumGateError('premium-confirmation-required')
            state=self._attempts();now=self.clock()
            if state['next_at']>now:raise PremiumGateError('premium-password-wait')
            try:self.vault.unlock(vault_password)
            except VaultError as error:
                if error.code=='unlock-failed':
                    count=min(1000,state['failures']+1)
                    self._atomic('attempts.json',json.dumps(dict(failures=count,next_at=now+min(900,2**min(count-1,10)))).encode())
                    raise PremiumGateError('premium-vault-password-rejected') from None
                if error.code in VAULT_INTEGRITY_ERRORS:
                    self.revoke_for_integrity_failure(error.code)
                raise
            self._capture_material()
            if not self._prompting:self._resolve_pending()
            self._error=None
            self._atomic('attempts.json',b'{"failures":0,"next_at":0}')
    def confirm(self,remember,*,expected_epoch=None):
        with self._lock:
            if self._error in VAULT_INTEGRITY_ERRORS:
                self._pending=False
                raise PremiumGateError(self._error)
            if not self._pending or self._closed or type(remember) is not bool:raise PremiumGateError('premium-confirmation-required')
            if expected_epoch is not None and expected_epoch!=self._epoch:raise PremiumGateError('stale-session')
            # Saved permission is independent of the key-custody record.
            self._atomic('activation-state',b'off\n')
            if not remember:self._remove_material()
            if remember and self._material is not None:self._write_protected('material.dpapi',self._material)
            self._write_protected('activation.dpapi',dict(purpose='pv-premium-permission-v1',verifier=self._verifier_id,enabled=remember))
            if remember:self._atomic('activation-state',b'on\n')
            self._enabled=True;self._remembered=remember;self._pending=False
    def _load_material(self):
        try:
            record=self._read_protected('material.dpapi')
            if record is None:
                self._material=None
                return
            if set(record)!={'salt','verify','key'}:raise ValueError()
            decoded={k:base64.b64decode(v,validate=True) for k,v in record.items()}
            if len(decoded['salt'])!=16 or len(decoded['verify'])!=32 or len(decoded['key'])!=32:raise ValueError()
        except Exception:raise PremiumGateError('premium-material-invalid') from None
        self._material=record
    def _capture_material(self):
        with self.vault._mutex:
            if self.vault._key is None:raise PremiumGateError('locked')
            self._material=dict(salt=self.vault._meta['salt'],verify=self.vault._meta['verify'],key=base64.b64encode(self.vault._key).decode())
    def _remove_material(self, *, owner_held=False):
        path=self._path('material.dpapi')
        # ファイルが無いときは書き込みロックを取らない（別インスタンスの保持と競合させない）。
        if native_io_path(path).exists():
            if not owner_held:
                self.vault._ensure_writable(self.vault._revision)
            native_io_path(path).unlink();_fsync_dir(self.root)
    def _restore_key(self):
        if self._material is not None:self.vault.unlock_derived(self._material)
    def restore_vault(self):
        with self._lock:
            self.require_borrow_authorized()
            status=self.vault.status()
            if status['inspection_error'] is not None:raise PremiumGateError(status['inspection_error'])
            if status['initialized'] and not status['open']:
                if self._material is None:self._error='premium-legacy-unlock-required';return False
                self._restore_key()
            if not self._verifying:self._resolve_pending()
            return self.vault.status()['open']

    def prepare_borrow(self,*,busy_held=False):
        with self._lock:
            self.require_enabled()
            self._resolve_pending(busy_held=busy_held)

    def _resolve_pending(self,*,busy_held=False):
        try:
            self.vault._resolve_pending_borrow(busy_held=busy_held)
        except VaultError as error:
            if error.code=='premium-recovery-failed':
                try:self.revoke_for_integrity_failure(error.code)
                except Exception:pass  # The in-memory permission is already OFF.
                self._error=error.code
            raise
    def initialize_vault(self,uids,secret):
        with self._lock:
            self.require_borrow_authorized()
            if self._material is None:raise PremiumGateError('premium-material-unavailable')
            self.vault.initialize_derived(self._material,uids,secret)
    def remember_local_unlock(self):
        with self._lock:
            self.require_enabled();self._capture_material()
            self._error=None
    def cancel(self):
        with self._lock:self._pending=False
    def _persist_off(self, *, write=None):
        state_saved=False
        try:
            (write or self._atomic)('activation-state',b'off\n')
            state_saved=True
        finally:
            try:
                proof=dict(purpose='pv-premium-permission-v1',verifier=self._verifier_id,enabled=False)
                if write is None:
                    self._write_protected('activation.dpapi',proof)
                else:
                    self._write_protected('activation.dpapi',proof,write=write)
            except Exception:
                if not state_saved:
                    # Revoking either independent ON record also prevents restoration.
                    if write is None:
                        self.vault._ensure_writable(self.vault._revision)
                    native_io_path(self._path('activation.dpapi')).unlink(missing_ok=True)
                    _fsync_dir(self.root)
                raise
    def disable(self):
        with self._lock:
            self._epoch+=1
            self._enabled=False;self._pending=False
            self._remembered=False
            settings_saved=False
            try:
                self._persist_off()
                settings_saved=True
            finally:
                self._material=None
                try:
                    initialized = self.vault.status()['initialized']
                    if initialized:self.vault.lock_explicitly()
                    else:self.vault.lock()
                except Exception as error:
                    if isinstance(error, VaultError) and error.code == 'autounlock-revoke-failed':
                        raise
                    raise PremiumDisableUnconfirmed(settings_saved=settings_saved) from error
    def close(self):
        with self._lock:self._closed=True;self._enabled=False;self._pending=False;self._material=None;self._epoch+=1
