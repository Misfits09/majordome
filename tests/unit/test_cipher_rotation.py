"""Credential cipher key rotation and production fail-closed behaviour."""

import base64
import re
import shutil
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from api.security_guards import production_config_problems
from api.services.credentials import decrypt_secret, encrypt_secret
from config_engine.crypto import CredentialCipher
from config_engine.exceptions import CredentialDecryptionError
from cryptography.fernet import Fernet, InvalidToken

# The keys published in the source of releases up to 0.18.
PUBLISHED_MASTER = "rocket-chat-default-development-encryption-key-32bytes!!"
PUBLISHED_MEMBER = "rocket-chat-development-symmetric-encryption-seed-2026"

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_old_ciphertext_stays_readable_after_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENCRYPTION_PREVIOUS_KEYS", raising=False)
    sealed = CredentialCipher("old-key-0123456789abcdef0123456789").encrypt("sk-secret")

    monkeypatch.setenv("ENCRYPTION_PREVIOUS_KEYS", "old-key-0123456789abcdef0123456789")
    rotated = CredentialCipher("new-key-0123456789abcdef0123456789")
    assert rotated.decrypt(sealed) == "sk-secret"
    # New writes use the primary key only.
    resealed = rotated.encrypt("sk-secret")
    monkeypatch.delenv("ENCRYPTION_PREVIOUS_KEYS")
    assert CredentialCipher("new-key-0123456789abcdef0123456789").decrypt(resealed) == "sk-secret"


def test_unknown_key_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENCRYPTION_PREVIOUS_KEYS", raising=False)
    sealed = CredentialCipher("key-a-0123456789abcdef0123456789").encrypt("x")
    with pytest.raises(CredentialDecryptionError):
        CredentialCipher("key-b-0123456789abcdef0123456789").decrypt(sealed)


def test_production_refuses_the_development_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("ENCRYPTION_MASTER_KEY", raising=False)
    with pytest.raises(CredentialDecryptionError):
        CredentialCipher()


def _published_member_cipher() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(sha256(PUBLISHED_MEMBER.encode()).digest()))


def test_a_members_secret_is_sealed_with_the_master_key_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "k" * 40)
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", "members-own-key")
    sealed = encrypt_secret("gho_member")
    with pytest.raises(InvalidToken):
        _published_member_cipher().decrypt(sealed.encode())
    assert CredentialCipher("k" * 40).open(sealed) == ("current", "gho_member")


def test_what_earlier_releases_sealed_with_published_keys_still_opens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = [
        CredentialCipher(PUBLISHED_MASTER).encrypt("gho_member"),
        _published_member_cipher().encrypt(b"gho_member").decode(),
    ]
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "k" * 40)
    assert [decrypt_secret(sealed) for sealed in old] == ["gho_member", "gho_member"]


def test_production_refuses_the_published_key_given_as_the_master_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", PUBLISHED_MASTER)
    assert any("ENCRYPTION_MASTER_KEY" in problem for problem in production_config_problems())
    with pytest.raises(CredentialDecryptionError):
        CredentialCipher()


def test_production_refuses_the_key_the_trial_compose_file_ships(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compose = (REPO_ROOT / "deploy" / "docker-compose.yml").read_text()
    shipped = re.search(r"ENCRYPTION_MASTER_KEY:-([^}]+)\}", compose)
    assert shipped
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", shipped[1])
    assert any("ENCRYPTION_MASTER_KEY" in problem for problem in production_config_problems())
    with pytest.raises(CredentialDecryptionError):
        CredentialCipher()


SWITCHES = ["MAJORDOME_RESEAL_AT_START", "MAJORDOME_ALLOW_LIMITED_MAINTENANCE"]


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_the_compose_files_pass_on_the_upgrade_switches(name: str) -> None:
    services = yaml.safe_load((REPO_ROOT / "deploy" / name).read_text())["services"]
    for switch in SWITCHES:
        assert f"${{{switch}" in services["backend"]["environment"].get(switch, "")


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")
def test_the_chart_gives_the_backend_the_upgrade_switches_an_operator_sets() -> None:
    command = ["helm", "template", "r", str(REPO_ROOT / "deploy" / "helm" / "platform")]
    command += [
        "--set",
        "auth.sessionSecret=s",
        "--set",
        "backend.encryption.masterKey=" + "k" * 40,
    ]
    command += ["--set", "backend.env.MAJORDOME_RESEAL_AT_START=false"]
    command += ["--set-string", "backend.env.MAJORDOME_ALLOW_LIMITED_MAINTENANCE=true"]
    done = subprocess.run(command, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    rendered = [doc for doc in yaml.safe_load_all(done.stdout) if doc]
    config = next(d for d in rendered if d["kind"] == "ConfigMap" and "ENVIRONMENT" in d["data"])
    assert [config["data"].get(switch) for switch in SWITCHES] == ["false", "true"]


@pytest.mark.parametrize(
    ("master", "listed"),
    [
        ("old-key\n", "old-key\n"),
        ("old-key\n", "other, old-key\n"),
        ("old-key\n", "old-key"),
        ("old-key", " old-key \n"),
    ],
)
def test_a_retired_key_read_from_a_file_still_opens_what_it_sealed(
    monkeypatch: pytest.MonkeyPatch, master: str, listed: str
) -> None:
    sealed = CredentialCipher(master).encrypt("sk-secret")
    monkeypatch.setenv("ENCRYPTION_PREVIOUS_KEYS", listed)
    assert CredentialCipher("new-key").open(sealed) == ("previous", "sk-secret")


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")
def test_the_chart_does_not_drop_retired_keys_that_it_cannot_pass_on() -> None:
    def render(*values: str) -> subprocess.CompletedProcess[str]:
        command = ["helm", "template", "r", str(REPO_ROOT / "deploy" / "helm" / "platform")]
        for value in ("auth.sessionSecret=s", "backend.encryption.existingSecret=keys", *values):
            command += ["--set", value]
        return subprocess.run(command, capture_output=True, text=True)

    ignored = render("backend.encryption.previousKeys=old")
    assert ignored.returncode != 0
    assert "existingSecretPreviousKeysKey" in ignored.stderr
    read = render("backend.encryption.existingSecretPreviousKeysKey=OLD_KEYS")
    assert read.returncode == 0, read.stderr
    assert "key: OLD_KEYS" in read.stdout


def test_a_cipher_made_before_the_environment_was_loaded_uses_the_configured_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ENCRYPTION_MASTER_KEY", raising=False)
    early = CredentialCipher()
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "k" * 40)
    assert CredentialCipher("k" * 40).open(early.encrypt("x")) == ("current", "x")
