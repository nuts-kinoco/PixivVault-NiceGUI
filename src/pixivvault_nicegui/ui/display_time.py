"""Format stored ISO timestamps for display in the user's local time."""
from datetime import datetime


def format_local_time(value, *, missing='不明', timespec='seconds'):
    if not value:
        return missing
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime('%Y-%m-%d %H:%M' if timespec == 'minutes' else '%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError, OverflowError, OSError):
        return missing


def format_local_date_or_time(value):
    if isinstance(value, str) and len(value) == 10:
        try:
            return datetime.fromisoformat(value).strftime('%Y-%m-%d')
        except ValueError:
            return '不明'
    return format_local_time(value, timespec='minutes')
