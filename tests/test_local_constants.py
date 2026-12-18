import ast
import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from nicegui import Client, ui

from pixivvault_nicegui.external_vault import ExternalVaultService, VaultError
from pixivvault_nicegui.external_vault_transport import OAUTH, ShaftTransport, VaultResponse, default_transport
from pixivvault_nicegui.local_constants import LocalConstants
from pixivvault_nicegui.local_tagger import LocalTagger, MODEL_PATH_UNCONFIGURED
from pixivvault_nicegui.novel_save_presentation import FIXTURE_AUTHORS, NovelSavePresentation, build_novel_ui_fixture
from pixivvault_nicegui.premium_gate import PremiumAuthorization
from pixivvault_nicegui.premium_gate_verifier import load_verifier
from pixivvault_nicegui.premium_read import require_borrow_ready, unavailable_message
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.premium_gate_view import PremiumGateDialog, dialog_error_message


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    monkeypatch.delenv('PIXIVVAULT_LOCAL_CONSTANTS', raising=False)
    monkeypatch.delenv('PIXIVVAULT_PREMIUM_STARTUP', raising=False)


def write_settings(path, values):
    path.write_text(json.dumps(values), encoding='utf-8')


def synthetic_settings(password):
    salt = secrets.token_bytes(32)
    rounds = 120_000
    return {
        'premium_salt_hex': salt.hex(),
        'premium_verifier_hex': hashlib.pbkdf2_hmac('sha256', password.encode(), salt, rounds).hex(),
        'premium_iterations': rounds,
        'vault_device_suffix_hex': secrets.token_hex(40),
        **{f'oauth_ios_{field}': secrets.token_urlsafe(24) for field in ('client_id', 'client_secret', 'salt')},
    }


def test_profile_path_lazy_read_cache_and_override(tmp_path, monkeypatch):
    profile = tmp_path / 'profile'
    profile.mkdir()
    profile_file = profile / 'local-constants.json'
    settings = LocalConstants(profile)
    write_settings(profile_file, {'label': 'profile setting'})
    assert settings.text('label') == 'profile setting'
    write_settings(profile_file, {'label': 'updated setting'})
    assert settings.text('label') == 'profile setting'
    override = tmp_path / 'override.json'
    write_settings(override, {'label': 'override setting'})
    monkeypatch.setenv('PIXIVVAULT_LOCAL_CONSTANTS', str(override))
    assert LocalConstants(profile).text('label') == 'override setting'
    monkeypatch.setenv('PIXIVVAULT_LOCAL_CONSTANTS', str(tmp_path / 'missing.json'))
    assert LocalConstants(profile).text('label') is None


@pytest.mark.parametrize('raw', ['{', '[]', 'null', b'\xff'])
def test_unreadable_json_is_unconfigured(tmp_path, raw):
    path = tmp_path / 'local-constants.json'
    path.write_bytes(raw if isinstance(raw, bytes) else raw.encode())
    settings = LocalConstants(tmp_path)
    assert load_verifier(settings) is None
    assert default_transport(settings).configuration_error == 'oauth-profile-unconfigured'
    vault = ExternalVaultService(tmp_path / 'vault', local_constants=settings)
    try:
        assert vault.configuration_error == 'vault-key-unconfigured'
    finally:
        vault.close()


def test_invalid_values_are_unconfigured(tmp_path):
    values = synthetic_settings('generated-test-password')
    values.update(premium_salt_hex='zz', premium_verifier_hex=['invalid'], premium_iterations=True,
                  vault_device_suffix_hex='aa', oauth_ios_client_secret=123)
    write_settings(tmp_path / 'local-constants.json', values)
    settings = LocalConstants(tmp_path)
    assert settings.hex_bytes('premium_salt_hex', min_length=1, max_length=64) is None
    assert settings.hex_bytes('premium_verifier_hex', min_length=32, max_length=32) is None
    assert settings.integer('premium_iterations', minimum=1, maximum=2_000_000) is None
    assert settings.text('oauth_ios_client_secret') is None
    assert load_verifier(settings) is None
    assert default_transport(settings).configuration_error == 'oauth-profile-unconfigured'
    with pytest.raises(VaultError, match='vault-key-unconfigured'):
        vault = ExternalVaultService(tmp_path / 'vault', local_constants=settings)
        try:
            vault.initialize('fixture password', '17', 'fixture signing key')
        finally:
            vault.close()
    assert not (tmp_path / 'vault').exists()


def test_missing_settings_report_each_feature_without_io(tmp_path):
    settings = LocalConstants(tmp_path)
    calls = []
    transport = ShaftTransport(lambda *args, **kwargs: calls.append(args), local_constants=settings)
    root = tmp_path / 'vault'
    vault = ExternalVaultService(root, transport=transport, local_constants=settings)
    try:
        gate = PremiumAuthorization(vault, local_constants=settings)
        assert gate.status()['error'] == 'premium-verifier-unconfigured'
        with pytest.raises(VaultError, match='premium-verifier-unconfigured'):
            gate.authenticate('fixture password')
        assert dialog_error_message(gate.status()['error']) == '検証値が未設定です。利用者環境の設定を確認してください。'
        with pytest.raises(VaultError, match='vault-key-unconfigured'):
            vault.initialize('fixture password', '17', 'fixture signing key')
        assert '未設定' in unavailable_message(vault.status()['configuration_error'])
        with pytest.raises(VaultError, match='oauth-profile-unconfigured'):
            transport.fetch_account(17, 'fixture signing key', {}, 0)
        assert '未設定' in unavailable_message(transport.configuration_error)
        assert calls == []
        assert not root.exists()
    finally:
        vault.close()
    assert LocalTagger('').verify() == MODEL_PATH_UNCONFIGURED


@pytest.mark.asyncio
async def test_missing_verifier_visible_in_existing_premium_dialog(tmp_path):
    root = tmp_path / 'vault'
    vault = ExternalVaultService(root)
    client = Client(ui.page('/_local_constants_missing'))
    try:
        with client:
            dialog = PremiumGateDialog(PremiumAuthorization(vault), default_uid_path=None)
            await dialog.request_enable()
            assert dialog.notice.text == '検証値が未設定です。利用者環境の設定を確認してください。'
            assert not root.exists()
            dialog.close()
    finally:
        client.delete()
        vault.close()


def test_product_services_read_profile_settings_and_check_password(tmp_path):
    profile = tmp_path / 'profile'
    profile.mkdir()
    password = secrets.token_urlsafe(24)
    values = synthetic_settings(password)
    write_settings(profile / 'local-constants.json', values)
    root = tmp_path / 'vault'
    services = ApplicationServices(external_vault_root=root, profile_root=profile)
    try:
        gate = services.premium_authorization
        vault = services.external_vault
        assert gate.status()['error'] is None
        assert vault.configuration_error is None
        assert vault.transport.configuration_error is None
        assert vault.transport.profiles[0].client_id == values['oauth_ios_client_id']
        gate.clock = lambda: 10
        with pytest.raises(VaultError, match='premium-password-rejected'):
            gate.authenticate(password + '-incorrect')
        assert gate.status()['retry_after'] == 1
        gate.clock = lambda: 12
        assert gate.authenticate(password)
        assert gate.status()['pending']
        assert gate.status()['retry_after'] == 0
    finally:
        services.close()


def test_configured_transport_uses_local_oauth_pair_and_signature(tmp_path):
    values = synthetic_settings('fixture password')
    write_settings(tmp_path / 'local-constants.json', values)
    calls = []

    def request(method, url, *, headers, body, timeout):
        calls.append((method, url, headers, body))
        return VaultResponse(200, {'access_token': 'fixture-access'} if url == OAUTH else {'illusts': []})

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    transport = ShaftTransport(request, local_constants=LocalConstants(tmp_path), clock=lambda: now)
    token, _ = transport._refresh_oauth('fixture-refresh')
    transport.ranking(token['access_token'])
    oauth, ranking = calls
    form = parse_qs(oauth[3].decode('ascii'))
    assert form['client_id'] == [values['oauth_ios_client_id']]
    assert form['client_secret'] == [values['oauth_ios_client_secret']]
    assert ranking[2]['x-client-hash'] == hashlib.md5(
        (now.isoformat(timespec='seconds') + values['oauth_ios_salt']).encode()).hexdigest()


def test_configured_vault_missing_oauth_never_publishes_refresh(tmp_path):
    settings = LocalConstants(tmp_path)
    write_settings(tmp_path / 'local-constants.json', {'vault_device_suffix_hex': secrets.token_hex(40)})
    calls = []
    transport = ShaftTransport(lambda *args, **kwargs: calls.append(args), local_constants=settings)
    root = tmp_path / 'vault'
    vault = ExternalVaultService(root, transport=transport, local_constants=settings)
    try:
        vault.initialize('fixture password', '17', 'fixture signing key')
        current = (root / 'CURRENT').read_bytes()
        with pytest.raises(VaultError, match='oauth-profile-unconfigured'):
            require_borrow_ready(vault)
        with pytest.raises(VaultError, match='oauth-profile-unconfigured'):
            vault.refresh()
        assert (root / 'CURRENT').read_bytes() == current
        assert calls == []
    finally:
        vault.close()


def test_existing_vault_is_preserved_and_legacy_device_wrap_remains_compatible(tmp_path, monkeypatch):
    config_path = tmp_path / 'deployed.json'
    values = synthetic_settings('fixture password')
    write_settings(config_path, values)
    monkeypatch.setenv('PIXIVVAULT_LOCAL_CONSTANTS', str(config_path))
    root = tmp_path / 'vault'
    vault = ExternalVaultService(root)
    try:
        vault.initialize('fixture password', '17', 'fixture signing key')
        binding = b'synthetic device binding'
        payload_key = vault._key
        salt = bytes(32)
        suffix = bytes.fromhex(values['vault_device_suffix_hex'])
        prk = hmac.digest(salt, binding + suffix, 'sha256')
        device_key = hmac.digest(prk, b'nana7mi-vault-autounlock-v1' + bytes([1]), 'sha256')
        nonce = secrets.token_bytes(12)
        legacy_envelope = nonce + AESGCM(device_key).encrypt(nonce, payload_key, None)
        assert vault.crypto.unwrap_key(legacy_envelope, binding=binding) == payload_key
        generation = vault._revision
    finally:
        vault.close()
    metadata_path = root / 'generations' / generation / 'settings.json'
    metadata = json.loads(metadata_path.read_bytes())
    metadata['autounlock'] = base64.b64encode(legacy_envelope).decode()
    write_settings(metadata_path, metadata)
    (root / 'premium-activation-state').write_bytes(b'off\n')
    (root / 'premium-material.dpapi').write_bytes(secrets.token_bytes(64))

    def inventory():
        return {path.relative_to(root): path.read_bytes() if path.is_file() else None
                for path in root.rglob('*')}

    before = inventory()
    monkeypatch.delenv('PIXIVVAULT_LOCAL_CONSTANTS')
    vault = ExternalVaultService(root)
    try:
        gate = PremiumAuthorization(vault)
        assert gate.status()['enabled'] is False
        assert vault.status()['initialized'] and not vault.status()['open']
        assert not vault.try_auto_unlock(binding=binding)
        for operation in (lambda: vault.unlock('fixture password'), vault.lock_explicitly,
                          lambda: vault.initialize('fixture password', '17', 'fixture signing key')):
            with pytest.raises(VaultError, match='vault-key-unconfigured'):
                operation()
    finally:
        vault.close()
    assert inventory() == before

    monkeypatch.setenv('PIXIVVAULT_LOCAL_CONSTANTS', str(config_path))
    vault = ExternalVaultService(root)
    try:
        vault.unlock('fixture password')
        assert vault.registered_uids() == [17]
    finally:
        vault.close()


@pytest.mark.parametrize('work_id,author_id', FIXTURE_AUTHORS.items())
def test_novel_demo_selects_synthetic_author(work_id, author_id):
    services = SimpleNamespace(novel_fixture_source=build_novel_ui_fixture(), closing=False,
                               novel_jobs=SimpleNamespace(current=lambda *args, **kwargs: None))
    preview = NovelSavePresentation(services).preview(work_id, 'TXT')
    assert preview.intent.author_id == author_id


def test_release_sources_have_no_redaction_stubs():
    source_root = Path(__file__).resolve().parents[1] / 'src'
    # Scan every Python/JS source including synthetic fixture modules. Tests
    # live outside src and deliberately exercise invalid input.
    # UI placeholder attributes, NUL validation and intentional False returns
    # are product logic. Match literal redaction markers and dead branches.
    pattern = re.compile(
        r"""(?i:<(?:mask|demo[^>\r\n]*)>)
            |\b(?:REDACTED|PLACEHOLDER|X{4,})\b
            |['"](?i:<redacted>|<placeholder>)['"]
            |\bfromhex\(\s*['"]00['"]\s*\)
            |^\s*(?:if|while)\s+False\s*:
            |^\s*raise\s+NotImplementedError\b""",
        re.MULTILINE | re.VERBOSE,
    )
    failures = []
    for path in source_root.rglob('*'):
        if path.suffix not in ('.py', '.js'):
            continue
        source = path.read_text(encoding='utf-8-sig')
        lines = {source.count('\n', 0, match.start()) + 1 for match in pattern.finditer(source)}
        if path.suffix == '.py':
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, (ast.Assign, ast.AnnAssign)) or not isinstance(node.value, ast.Constant):
                    continue
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                value = node.value.value
                if value == bytes(1) or (isinstance(value, (str, bytes)) and len(value) <= 1
                        and any(isinstance(target, ast.Name)
                                and re.search(r'SALT|VERIFIER|SECRET|CLIENT_ID|KEY|TOKEN', target.id)
                                for target in targets)):
                    lines.add(node.lineno)
        failures.extend(f'{path.relative_to(source_root)}:{line}' for line in sorted(lines))
    assert not failures, 'Release redaction at ' + ', '.join(failures)
