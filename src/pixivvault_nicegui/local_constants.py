"""Optional installation values, loaded once per application profile."""

import json
import os
import re
from functools import cached_property
from pathlib import Path

from .fs_paths import native_io_path


class LocalConstants:
    def __init__(self, profile_root=None):
        override = os.environ.get('PIXIVVAULT_LOCAL_CONSTANTS')
        self._path = (Path(override) if override else
                      Path(profile_root) / 'local-constants.json' if profile_root is not None else None)

    @cached_property
    def _values(self):
        if self._path is None:
            return {}
        try:
            with native_io_path(self._path).open(encoding='utf-8-sig') as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                return {}
            values = json.loads(raw)
        except (OSError, ValueError, RecursionError):
            return {}
        return values if type(values) is dict else {}

    def text(self, key):
        value = self._values.get(key)
        if type(value) is not str or not value.strip():
            return None
        if any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
            return None
        return value

    def hex_bytes(self, key, *, min_length, max_length):
        value = self.text(key)
        if (value is None or not 2 * min_length <= len(value) <= 2 * max_length
                or len(value) % 2 or re.fullmatch(r'[0-9a-fA-F]+', value) is None):
            return None
        return bytes.fromhex(value)

    def integer(self, key, *, minimum, maximum, default=None):
        value = self._values.get(key, default)
        return value if type(value) is int and minimum <= value <= maximum else None
