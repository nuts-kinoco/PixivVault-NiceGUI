import json
from uuid import uuid4

from pixivvault_nicegui.external_public_profiles import configured_profiles
from pixivvault_nicegui.local_constants import LocalConstants


def test_android_profile_registered_public_pair(tmp_path, monkeypatch):
    keys = ("client_id", "client_secret", "salt")
    android = {key: f"test-android-{key}-{uuid4().hex}" for key in keys}
    ios = {key: f"test-ios-{key}-{uuid4().hex}" for key in keys}
    settings_path = tmp_path / "local-constants.json"
    monkeypatch.setenv("PIXIVVAULT_LOCAL_CONSTANTS", str(settings_path))
    values = {f"oauth_android_{key}": value for key, value in android.items()}
    values.update({f"oauth_ios_{key}": value for key, value in ios.items() if key != "salt"})
    settings_path.write_text(json.dumps(values), encoding="utf-8")

    profile, = configured_profiles(LocalConstants())
    assert profile["os"] == "android"
    assert profile["ua"].startswith("PixivAndroidApp/")
    assert {key: profile[key] for key in keys} == android

    values["oauth_ios_salt"] = ios["salt"]
    settings_path.write_text(json.dumps(values), encoding="utf-8")
    profiles = {profile["os"]: profile for profile in configured_profiles(LocalConstants())}
    assert profiles.keys() == {"ios", "android"}
    assert profiles["ios"]["ua"].startswith("PixivIOSApp/")
    assert {key: profiles["ios"][key] for key in keys} == ios
    assert {key: profiles["android"][key] for key in keys} == android
