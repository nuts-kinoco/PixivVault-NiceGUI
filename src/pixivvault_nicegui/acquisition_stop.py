"""Carry existing acquisition refusals across fallbacks; never decide when to stop."""


class RemoteRateStopped(RuntimeError):
    """Process stop across the sanitized remote image boundary."""


def is_transient_gate_busy(error):
    """Only plain lock contention can wait; a stop or cleanup fault must still close."""
    from .managed_network_stop_gate import ManagedNetworkGateBusy

    return (isinstance(error, ManagedNetworkGateBusy) and error._known_stop is None
            and not getattr(error, 'gate_cleanup_errors', ())
            and not getattr(error, 'cleanup_failed', False))


def stop_code(error):
    """Only explicit stop types and the policy-stamped 429 are terminal.

    Do not parse messages or follow causes. An individual denial (403/404)
    or a retryable 429 is not a signal to stop other work.
    """
    from .managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkStopped
    from .pixiv_read_client import HTTPStatusRejected

    if isinstance(error, RemoteRateStopped) or (
        isinstance(error, HTTPStatusRejected) and error.status_code == 429
        and getattr(error, 'process_rate_stopped', False) is True
    ):
        return 'process_rate_stopped'
    if isinstance(error, ManagedNetworkStopped):
        return 'network_stopped'
    if is_transient_gate_busy(error):
        return 'network_gate_busy'  # a distinct refusal, never permission to fall back
    if isinstance(error, ManagedNetworkGateStorageError):
        return 'network_gate_unavailable'
    return None


def propagate_stop(error):
    """Call only inside an except block, before considering any fallback."""
    if stop_code(error):
        raise
