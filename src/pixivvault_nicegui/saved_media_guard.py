"""Shared state for saved-media startup verification and its consumers."""

from threading import RLock


PENDING = 'pending'
VERIFIED = 'verified'
CORRUPT = 'corrupt'
UNTRACKED = 'untracked'
PRODUCING = 'producing'
FAILED = 'failed'


class MediaVerificationPending(ValueError):
    """The saved generation has not finished startup verification."""


class MediaVerificationState:
    """Thread-safe, process-local state; an untracked item still needs its normal checks."""

    def __init__(self, *, initializing=False):
        self._lock = RLock()
        self._states = {}
        self._failed = False
        self._initializing = initializing
        self._revision = 0

    def finish_initialization(self):
        with self._lock:
            if self._initializing:
                self._initializing = False
                self._revision += 1

    def fail(self):
        with self._lock:
            if not self._failed:
                self._failed = True
                self._revision += 1

    def all_settled(self):
        """A completed check may have confirmed damage that settings can repair."""
        with self._lock:
            return (not self._initializing and not self._failed
                    and all(status in (VERIFIED, CORRUPT) for status, _ in self._states.values()))

    def require_available(self):
        with self._lock:
            if self._failed:
                raise RuntimeError('保存データを確認できませんでした。保存先を確認して再起動してください。')

    def has_pending(self, kind):
        with self._lock:
            self.require_available()
            return any(item_kind == kind and status == PENDING
                       for (item_kind, _), (status, _) in self._states.items())

    def coverage(self, kind):
        """Monotonic observation of completion for a verified baseline."""
        with self._lock:
            self.require_available()
            complete = not self._initializing and not any(
                item_kind == kind and status == PENDING
                for (item_kind, _), (status, _) in self._states.items())
            return self._revision, complete

    def mark(self, kind, key, state, *, generation=None):
        if state not in (PENDING, VERIFIED, CORRUPT):
            raise ValueError('invalid media verification state')
        with self._lock:
            if self._states.get((kind, key)) != (state, generation):
                self._states[kind, key] = (state, generation)
                self._revision += 1

    def status(self, kind, key, *, generation=None, ignore_initializing=False):
        with self._lock:
            self.require_available()
            item = self._states.get((kind, key))
            if item is None:
                return PENDING if self._initializing and not ignore_initializing else UNTRACKED
            state, tracked_generation = item
            if generation is not None and tracked_generation is not None and generation != tracked_generation:
                return PENDING
            return state

    def is_verified_generation(self, kind, key, generation):
        """Require an exact generation proof for derived-data publication."""
        if generation is None:
            return False
        with self._lock:
            self.require_available()
            return self._states.get((kind, key)) == (VERIFIED, generation)

    def has_verified_outside(self, kind, keys):
        """Can discovery add anything to a verified-only catalog?"""
        with self._lock:
            self.require_available()
            return any(k == kind and status == VERIFIED and key not in keys
                       for (k, key), (status, _) in self._states.items())

    def is_checked_generation(self, kind, key, generation):
        """A complete baseline requires a terminal proof for this generation."""
        if generation is None:
            return False
        with self._lock:
            self.require_available()
            return self._states.get((kind, key)) in ((VERIFIED, generation), (CORRUPT, generation))

    def reject_verified(self, kind, key, generation):
        """A failed read of a pinned page cannot disqualify a newer generation."""
        with self._lock:
            if self._states.get((kind, key)) == (VERIFIED, generation):
                self._states[kind, key] = (CORRUPT, generation)
                self._revision += 1

    def finish_pending(self, kind, key, generation, state):
        """Complete only the generation that was actually checked."""
        if state not in (VERIFIED, CORRUPT):
            raise ValueError('invalid completed verification state')
        with self._lock:
            if self._states.get((kind, key)) == (PENDING, generation):
                self._states[kind, key] = (state, generation)
                self._revision += 1

    def pending_generation(self, kind, key):
        with self._lock:
            state, generation = self._states.get((kind, key), (None, None))
            return generation if state == PENDING else None

    def replace_pending(self, kind, key, expected, generation, state):
        """Settle an obsolete startup target after verifying the latest index."""
        with self._lock:
            if self._states.get((kind, key)) != (PENDING, expected):
                return
            if generation is None:
                del self._states[kind, key]
            else:
                self._states[kind, key] = (state, generation)
            self._revision += 1

    def admit_checked(self, kind, key, generation):
        """Publish a verified, previously untracked generation without overwriting startup state."""
        with self._lock:
            if not self._failed and not self._initializing and (kind, key) not in self._states:
                self._states[kind, key] = (VERIFIED, generation)
                self._revision += 1

    def observe_listing(self, kind, key, generation):
        """A changed external location must earn its own byte verification."""
        with self._lock:
            previous = self._states.get((kind, key))
            if (previous and previous[0] in (VERIFIED, CORRUPT)
                    and isinstance(previous[1], tuple) and previous[1]
                    and str(previous[1][0]).startswith('author-zip/') and previous[1] != generation):
                del self._states[kind, key]
                self._revision += 1


def verification_state(owner):
    """An owner without a startup tracker retains its normal per-read verification."""
    return getattr(owner, '_media_verification', None)


def published_verified(owner, kind, key, generation):
    """A producer calls this only after committing its already verified generation."""
    state = verification_state(owner)
    if state is not None:
        state.mark(kind, key, VERIFIED, generation=generation)


def media_status(owner, kind, key, *, generation=None):
    state = verification_state(owner)
    return UNTRACKED if state is None else state.status(kind, key, generation=generation)


def require_media_ready(owner, kind, key, *, generation=None):
    status = media_status(owner, kind, key, generation=generation)
    if status == PENDING:
        raise MediaVerificationPending('保存データを確認中です。')
    if status == CORRUPT:
        raise ValueError('保存データが破損しています。')
    return status


def require_ugoira_generation(owner, job_id, receipt, *, producing=False):
    """Keep a producer's in-flight result distinct from a published completion."""
    job = owner.jobs.retained_job(job_id)
    if job is None:
        raise MediaVerificationPending('保存データを確認中です。')
    if producing and job.state != 'done':
        state = verification_state(owner)
        status = UNTRACKED if state is None else state.status(
            'ugoira', job_id, generation=receipt, ignore_initializing=True)
        if status == PENDING:
            raise MediaVerificationPending('保存データを確認中です。')
        if status == CORRUPT:
            raise ValueError('保存データが破損しています。')
        return PRODUCING
    status = require_media_ready(owner, 'ugoira', job_id, generation=receipt)
    if job.state == 'done' and job.result == receipt:
        return status
    raise MediaVerificationPending('保存データを確認中です。')


def saved_job_verification(services, job):
    if job.state != 'done':
        return UNTRACKED
    if job.kind.startswith('ugoira-'):
        owner, kind, key, generation = getattr(services, 'ugoira', None), 'ugoira', job.job_id, job.result
    elif job.kind == 'pixiv-illust':
        owner, kind, key, generation = getattr(services, 'managed_downloads', None), 'image', job.target_id, None
    else:
        return UNTRACKED
    if owner is None:
        return UNTRACKED
    try:
        return media_status(owner, kind, key, generation=generation)
    except RuntimeError:
        return FAILED


def require_verified_startup(services):
    startup = getattr(services, 'media_startup', None)
    if startup is not None and getattr(startup, 'failed', False):
        raise RuntimeError('保存データを確認できませんでした。保存先を確認して再起動してください。')


class SavedMediaCheckpoint:
    """Also stop an already running export at its existing checkpoints."""

    def __init__(self, services, context):
        self._services = services
        self._context = context

    def checkpoint(self):
        require_verified_startup(self._services)
        return self._context.checkpoint()

    def __getattr__(self, name):
        return getattr(self._context, name)
