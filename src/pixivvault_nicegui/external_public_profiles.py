"""Fixed original public protocol profiles from 3ac3aa0. No user credentials."""
_APP_VERSION = "8.6.10"

_APP_OS_VERSION = "26.5"

_DEVICE_MODEL = "iPhone16,2"

_USER_AGENT = f"PixivIOSApp/{_APP_VERSION} (iOS {_APP_OS_VERSION}; {_DEVICE_MODEL})"

_X_CLIENT_HASH_SECRET = '<MASK>'

OAUTH_PROFILES = (
    {
        "name": "ios",
        "client_id": '<MASK>',
        "client_secret": '<MASK>',
        "ua": _USER_AGENT,
        "os": "ios",
        "os_version": _APP_OS_VERSION,
        "version": _APP_VERSION,
        "salt": _X_CLIENT_HASH_SECRET,
    },
    {
        "name": "android",
        "client_id": '<MASK>',
        "client_secret": '<MASK>',
        "ua": "PixivAndroidApp/5.0.234 (Android 11; Pixel 5)",
        "os": "android",
        "os_version": "11",
        "version": "5.0.234",
        "salt": '<MASK>',
    },
)

