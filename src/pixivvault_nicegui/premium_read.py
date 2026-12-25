"""Borrowed read routing; own Cookie sessions never receive borrowed tokens."""
from contextlib import nullcontext
import math
import time

from .external_vault import VAULT_INTEGRITY_ERRORS, VaultError
from .job_failure import job_failure_text

_LOCKED_VAULT_GUIDANCE = '上のトグルを ON にしてパスワードを入力してください。'
BORROW_STATE_ERROR = '借用プレミアムを利用できないため、OFF にしました。'

WAIT_CODES = frozenset(('account-cooldown', 'borrowed-rate-limited',
    'borrow-accounts-cooling-down', 'payout-limit', 'rate-limited', 'backoff'))
AVAILABILITY_CODES = WAIT_CODES | frozenset(('busy','locked','token-unavailable',
    'payout-failed','payout-auth-rejected','shaft-verification','expired-payout','short-payout','oauth-failed','not-premium',
    'transport-unavailable','invalid-payout','refresh-token-rejected','premium-read-rejected',
    'borrow-accounts-unavailable','paging-account-unavailable','stale-page','invalid-grant',
    'borrow-unsupported','restart-borrowed-read'))

def borrow_wait_message(code):
    if code == 'busy':
        return '借用アカウントの準備中です。しばらくしてから再試行してください。'
    if code in ('account-cooldown', 'borrowed-rate-limited', 'borrow-accounts-cooling-down'):
        return '借用の利用枠が空くまで通信を止めました。しばらくしてから再試行してください。'
    if code in ('payout-limit', 'rate-limited', 'backoff'):
        return '借用の取得枠が空くまで通信を止めました。しばらくしてから再試行してください。'
    return None

def unavailable_message(code, *, reason=None):
    waiting = borrow_wait_message(reason if code == 'borrow-accounts-unavailable' else code)
    if waiting:
        return waiting
    if code == 'borrow-accounts-unavailable' and reason == 'not-premium':
        return '利用できる借用アカウントがありません。候補に非プレミアムのアカウントが含まれています。'
    return {
        'shaft-verification':'借用サービスから確認画面が返ったため、借用を中断しました。',
        'not-premium':'返された借用アカウントは非プレミアムです。',
        'payout-auth-rejected':'署名キーまたは登録 UID が使えません。内容を確認してください。',
        'expired-payout':'Shaft から届いた借用アカウントは失効しています。',
        'fallback-date-range-unavailable':'本人の経路では期間指定を適用できません。借用プレミアムを有効にしてください。',
        'invalid-search-date':'検索期間を YYYY-MM-DD で指定し、開始日を終了日以前にしてください。',
        'paging-account-unavailable':'この検索で使用した借用アカウントを利用できないため、続きの取得を止めました。先頭から再検索してください。',
        'stale-page':'検索条件または借用の状態が変わりました。先頭から再検索してください。',
        'premium-disabled': _LOCKED_VAULT_GUIDANCE,
        'borrow-accounts-unavailable': (
            '借用の取得枠かアカウントを利用できないため、通信を止めました。'
            'しばらくしてから再試行してください。'),
        'premium-budget-unavailable':'借用の利用回数を確認できませんでした。',
        'vault-state-unavailable':(
            '借用プレミアムの状態を確認できませんでした。保存先の読み書きを確認し、'
            '「API切り替え」を ON にしてパスワードを入力してください。'
            '入力画面が出ない場合は「保存した解錠情報を削除」してから再度お試しください。'),
        'premium-verifier-unconfigured':'検証値が未設定です。利用者環境の設定を確認してください。',
        'vault-key-unconfigured':'保管庫の鍵導出設定が未設定です。利用者環境の設定を確認してください。',
        'oauth-profile-unconfigured':'借用アカウントの認証設定が未設定です。利用者環境の設定を確認してください。',
        'premium-recovery-failed': BORROW_STATE_ERROR,
        'socket-shutdown-unverified':'前の借用通信が終了したか確認できないため、通信を止めました。',
        'borrow-stop-unverified':'取得停止や前回の通信結果を確認できないため、通信を止めました。取得の状態を確認してください。',
        'locked': _LOCKED_VAULT_GUIDANCE,
        'vault-unlock-required': _LOCKED_VAULT_GUIDANCE,
        'borrow-unsupported':'この条件では借用プレミアムを利用できません。',
        'public-illust-unavailable':'作品の公開情報を取得できませんでした。',
        'invalid-response':'作品情報の応答を確認できませんでした。',
        'transport-unavailable':'借用アカウントとの接続を利用できません。',
        'premium-read-rejected':'この条件での取得を借用先が受け付けませんでした。',
        'viewer-read-bad-request':'作品情報の要求を受け付けませんでした。作品の条件や要求内容を確認してください。',
        'viewer-work-unavailable':'借用したアカウントでは作品情報を取得できませんでした。作品が存在しないか、閲覧できない可能性があります。',
        'invalid-grant':'借用アカウントの認証が無効です。',
        'oauth-failed':'借用アカウントの認証に失敗しました。接続状態を確認してください。',
        'token-unavailable':'いま使える借用アカウントがありません。',
        'restart-borrowed-read':'現在の一覧は本人の経路で取得しました。先頭から取得する経路を選んでください。',
        'verification-pending':job_failure_text('verification_pending'),
        'pixiv-network-stopped':'通信の停止状態を確認しました。「取得停止の確認・回復」で状態を確認してください。自動で再送しません。',
        'pixiv-outcome-uncertain':'前回の通信結果を確認できないため、借用を止めました。',
    }.get(code)

def borrowed_ready(vault):
    if vault is None:return False
    status=vault.status()
    gate=getattr(vault,'premium_authorization',None)
    return bool((gate is None or gate.status()['enabled']) and status.get('open') and status.get('mode')=='nana7mi'
                and status.get('transport_available',True) and not status.get('oauth_configuration_error'))


def borrow_enabled(vault):
    if vault is None:
        return False
    gate = getattr(vault, 'premium_authorization', None)
    if gate is not None:
        state = gate.status()
        if state.get('error') == 'premium-recovery-failed':
            raise VaultError('premium-recovery-failed')
        if state.get('error') in ('premium-restore-unconfirmed', 'invalid-ciphertext',
                                 'invalid-generation', 'invalid-vault'):
            raise VaultError('vault-state-unavailable')
        return state['enabled']
    # The bare vault is also used by callers that provide their own activation.
    return borrowed_ready(vault)


class BorrowedReadUnavailable(VaultError):
    def __init__(self, code, *, reason=None, may_use_own=False, own_note='', retry_seconds=None):
        super().__init__(code)
        self.reason = reason
        self.may_use_own = may_use_own
        self.own_note = own_note
        self.retry_seconds = retry_seconds

    def message(self):
        return unavailable_message(self.code, reason=self.reason) or '借用アカウントで取得できませんでした。'

    def wait_message(self):
        if self.retry_seconds is not None:
            return f'取得時の待ち時間の目安：あと {self.retry_seconds} 秒。'
        if self.code == 'busy':
            return '準備が終わるまでお待ちください（残り時間は未定です）。'
        return ''


def require_own_read_safe(vault):
    """Preflight for an explicit route choice. The reader still checks at send."""
    if vault is None:
        return
    inspect = getattr(getattr(vault, 'transport', None), 'inspect_network_stop', None)
    if callable(inspect):
        state = inspect()['state']
        if state == 'stopped':
            raise VaultError('pixiv-network-stopped')
        if state != 'clear':
            raise VaultError('borrow-stop-unverified')
    _require_own_read_storage(vault)


def _require_own_read_storage(vault):
    verify = getattr(vault, 'require_own_read_safe', None)
    if callable(verify):
        verify()
    elif vault is not None:
        _require_known_vault(vault.status())


def own_read_scope(vault, *, explicit):
    if not explicit:
        return nullcontext()
    require_own_read_safe(vault)
    from .request_policy import request_scope
    # The reader already holds its network admission at dispatch. Recheck
    # local vault state without querying the reader's own in-flight marker.
    return request_scope(before_send=lambda: _require_own_read_storage(vault))


def _require_known_vault(status):
    if status.get('oauth_review_required'):
        raise VaultError('pixiv-outcome-uncertain')
    if status.get('configuration_error'):
        raise VaultError(status['configuration_error'])
    if (status.get('inspection_error') or status.get('socket_shutdown_unverified')
            or status.get('auto_unlock_state') == 'unknown' or status.get('auto_unlock_save_failed')):
        raise VaultError('vault-state-unavailable')


def require_borrow_ready(vault):
    status = vault.status()
    prepare = getattr(vault, '_prepare_borrow', None)
    if status.get('oauth_review_required') and callable(prepare):
        prepare()
        status = vault.status()
    if status.get('inspection_error') in VAULT_INTEGRITY_ERRORS:
        gate = getattr(vault, 'premium_authorization', None)
        if gate is not None:
            gate.revoke_for_integrity_failure(status['inspection_error'])
    _require_known_vault(status)
    if status.get('oauth_configuration_error'):
        raise VaultError(status['oauth_configuration_error'])
    if not status.get('open'):
        raise VaultError('locked')
    if not status.get('transport_available', True):
        raise VaultError('transport-unavailable')
    if status.get('mode') != 'nana7mi':
        raise VaultError('token-unavailable')
    if status.get('busy'):
        raise VaultError('busy')


def pool_retry_wait(vault):
    """Local estimate only. A ready slot must not be hidden by another slot's cooldown."""
    status = getattr(vault, 'premium_pool_status', None)
    if callable(status):
        return min((slot['wait'] for slot in status()), default=0)
    return 0


def borrow_failure(vault, error, reader, own_note, *, own_supported=True, extra_codes=()):
    """Offer a fresh choice only for a known availability failure."""
    if error.code not in AVAILABILITY_CODES and error.code not in extra_codes:
        raise error
    try:
        require_own_read_safe(vault)
    except VaultError as preflight:
        if error.code != 'locked' or preflight.code != 'vault-unlock-required':
            raise
        # Offer the choice with instructions; an explicit own read still
        # checks the shared STOP and the saved vault state before dispatch.
        own_note = '自分の Cookie で開く場合も、先に保管庫を開いてください。 ' + own_note
    wait = None
    reason = getattr(error, 'reason', None)
    if ((reason or error.code) in WAIT_CODES or (reason or error.code) in ('oauth-failed', 'expired-payout')
            or error.code in ('paging-account-unavailable', 'token-unavailable')):
        retry_at = getattr(error, 'retry_at', None)
        if retry_at is not None:
            wait = retry_at - getattr(vault, 'clock', time.time)()
        elif error.code != 'paging-account-unavailable':
            wait = pool_retry_wait(vault)
    return BorrowedReadUnavailable(error.code, reason=reason, may_use_own=reader is not None and own_supported,
                                   own_note=own_note if reader is not None else '',
                                   retry_seconds=math.ceil(wait) if wait is not None and wait > 0 else None)


def own_search_note(sort, bookmark_min, *, date_range=False):
    if date_range:
        return '本人の経路では期間を指定できません。期間を解除すると本人の経路を選べます。'
    ignored = []
    if sort == 'popular_desc':
        ignored.append('人気順')
    elif sort == 'date_asc':
        ignored.append('投稿が古い順')
    if bookmark_min:
        ignored.append('ブクマ数下限')
    scope = '本人の Cookie では新着順の先頭ページを開きます。'
    return scope + (f'「{"」「".join(ignored)}」は適用されません。' if ignored else '')


def borrowed_search_order_label(sort):
    return ('人気順（プレミアム）・借用アカウント・R-18 絞り込み未適用（原 API）' if sort=='popular_desc'
            else '借用プレミアム検索・R-18 絞り込み未適用（原 API）')


class PremiumSearch:
    """Search adapter used by personal search and tag rankings."""
    def __init__(self,vault,reader=None,*,preserve_expiry=False):
        self.vault=vault;self.reader=reader;self.preserve_expiry=preserve_expiry
    def available(self):return borrowed_ready(self.vault) or self.reader is not None
    def requestable(self):
        try:
            return borrow_enabled(self.vault)
        except VaultError:
            return True  # Surface the saved-state error through load().
    def search(self,word,bookmark_min=0,*,sort='popular_desc',r18=False,exclude_ai=False,offset=0,start_date=None,end_date=None,page_session=None,own_once=False,borrow_only=False):
        from .external_vault_transport import search_params
        validated=search_params(word,bookmark_min,sort=sort,r18=r18,exclude_ai=exclude_ai,offset=offset,start_date=start_date,end_date=end_date)
        dates={k:validated[k] for k in ('start_date','end_date') if k in validated}
        enabled=borrow_enabled(self.vault)
        if own_once and (page_session is not None or offset or borrow_only):
            raise VaultError('stale-page')
        if borrow_only or page_session is not None or (enabled and not own_once):
            try:
                if not enabled:
                    raise VaultError('paging-account-unavailable' if page_session is not None else 'premium-disabled')
                require_borrow_ready(self.vault)
                paging={'with_page_session':True} if getattr(self.vault,'supports_page_sessions',False) else {}
                if paging and offset and page_session is None:
                    raise VaultError('paging-account-unavailable')
                if page_session is not None:paging['page_session']=page_session
                packet=self.vault.search(word,bookmark_min,sort=sort,r18=r18,exclude_ai=exclude_ai,offset=offset,**dates,**paging)
                if self.preserve_expiry and packet.get('_borrow_warning')=='expired-payout':
                    import logging
                    logging.getLogger(__name__).warning('個人検索: Shaftの払い出しが失効済みです（expired-payout）。別の登録で検索を継続しました。')
                return dict(packet,order_label=borrowed_search_order_label(sort), _read_route='borrowed')
            except VaultError as error:
                if self.preserve_expiry and (getattr(error,'warning',None)=='expired-payout'
                        or (getattr(error,'reason',None) or error.code)=='expired-payout'):
                    import logging
                    logging.getLogger(__name__).warning('個人検索: Shaftの払い出しが失効済みです（expired-payout）。')
                    if (getattr(error,'reason',None) or error.code)=='expired-payout':
                        error = VaultError('expired-payout')
                if page_session is not None and error.code == 'locked':
                    error = VaultError('paging-account-unavailable')
                raise borrow_failure(self.vault, error, self.reader,
                                     own_search_note(sort,bookmark_min,date_range=bool(dates)),
                                     own_supported=not dates) from None
        if dates:raise VaultError('fallback-date-range-unavailable')
        if self.reader is None:raise VaultError('token-unavailable')
        if offset:raise VaultError('fallback-page-unavailable')
        with own_read_scope(self.vault,explicit=own_once):
            self.reader.require_identity()
            packet=self.reader.search_illusts(word,page=1,order='date_d',mode='r18' if r18 else 'safe')
        if type(packet) is not dict or type(packet.get('works')) is not list:raise VaultError('invalid-response')
        rows=[]
        for raw in packet['works']:
            if type(raw) is not dict or not raw.get('id'):continue
            rows.append(dict(id=raw['id'],title=raw.get('title',''),
                user=dict(id=raw.get('user_id'),name=raw.get('user_name','')),
                type={0:'illust',1:'manga',2:'ugoira'}.get(raw.get('illust_type',0),'illust'),
                image_urls=dict(medium=raw.get('thumbnail_url')),
                tags=[dict(name=t) for t in raw.get('tags',[])],
                **{k:raw[k] for k in ('page_count','x_restrict','create_date') if k in raw},
                **({'illust_ai_type':raw['ai_type']} if 'ai_type' in raw else {})))
        return dict(illusts=rows,next_url=None,_read_route='own',
            order_label='新着順のみ（本人の経路）・人気順／ブクマ数下限は未適用')
