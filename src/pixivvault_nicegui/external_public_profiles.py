"""Public protocol metadata for client profiles configured by the installation."""
_APP_VERSION = "8.6.10"

_APP_OS_VERSION = "26.5"

_DEVICE_MODEL = "iPhone16,2"

_USER_AGENT = f"PixivIOSApp/{_APP_VERSION} (iOS {_APP_OS_VERSION}; {_DEVICE_MODEL})"

_PROFILE_METADATA = (
    {
        "ua": _USER_AGENT,
        "os": "ios",
        "os_version": _APP_OS_VERSION,
        "version": _APP_VERSION,
    },
    {
        "ua": "PixivAndroidApp/5.0.234 (Android 11; Pixel 5)",
        "os": "android",
        "os_version": "11",
        "version": "5.0.234",
    },
)


def configured_profiles(settings):
    for metadata in _PROFILE_METADATA:
        values = {key: settings.text(f"oauth_{metadata['os']}_{key}")
                  for key in ('client_id', 'client_secret', 'salt')}
        if all(values.values()):
            yield {**metadata, **values}

