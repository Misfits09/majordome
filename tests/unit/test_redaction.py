"""Unit tests for the redaction pipeline.

Covers both directions the spec calls out: positive cases remove the secret and record
that a redaction happened, and negative cases leave legitimate content byte-identical so
the pipeline cannot quietly corrupt ordinary tool output.
"""

from __future__ import annotations

import time

import pytest
from api.services.redaction import (
    REDACTION_MARKER,
    RedactionPolicy,
    Redactor,
    fingerprint,
)


def test_secret_patterns_are_redacted_and_counted() -> None:
    redactor = Redactor()
    text = (
        "Set OPENAI_KEY=sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345 and "
        "token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789."
    )

    result = redactor.redact(text)

    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345" not in result.text
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" not in result.text
    assert REDACTION_MARKER.format(label="openai_key") in result.text
    assert REDACTION_MARKER.format(label="github_token") in result.text
    assert result.count == 2
    assert result.applied is True


def test_private_key_and_assignment_are_redacted() -> None:
    redactor = Redactor()
    text = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow...\npassword: hunter2swordfish"

    result = redactor.redact(text)

    assert "PRIVATE KEY-----" not in result.text
    assert "hunter2swordfish" not in result.text
    assert result.count >= 2


def test_ordinary_output_is_left_byte_identical() -> None:
    redactor = Redactor()
    text = "3 passed, 0 failed in 0.42s\nOn branch main\nnothing to commit"

    result = redactor.redact(text)

    assert result.text == text
    assert result.count == 0
    assert result.applied is False
    assert result.fingerprints == ()


def test_disabled_policy_is_a_no_op() -> None:
    redactor = Redactor(RedactionPolicy(enabled=False))

    result = redactor.redact("secret: sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345")

    assert result.text == "secret: sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    assert result.count == 0


def test_pii_is_preserved_by_default_and_scrubbed_when_enabled() -> None:
    text = "Contact ada@example.com or call +1 415 555 0100."
    assert Redactor().redact(text).text == text

    enabled = Redactor(RedactionPolicy(pii_enabled=True))
    result = enabled.redact(text)

    assert "ada@example.com" not in result.text
    assert "415" not in result.text
    assert result.count >= 2


def test_org_patterns_apply_and_invalid_patterns_are_ignored() -> None:
    policy = RedactionPolicy(extra_patterns=(r"INTERNAL-\d{4}", r"(unclosed"))
    redactor = Redactor(policy)

    result = redactor.redact("ticket INTERNAL-1234 is open")

    assert "INTERNAL-1234" not in result.text
    assert REDACTION_MARKER.format(label="org") in result.text
    assert result.count == 1


def test_fingerprint_correlates_without_revealing_the_value() -> None:
    secret = "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    redactor = Redactor()

    result = redactor.redact(f"key={secret}")

    assert result.fingerprints == (fingerprint(secret),)
    assert secret not in result.fingerprints[0]
    assert result.fingerprints[0].endswith("2345")


def test_memory_hook_adapter_returns_text_and_count() -> None:
    redactor = Redactor()

    scrubbed, count = redactor.redact_text("token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")

    assert count == 1
    assert "ghp_" not in scrubbed


def test_policy_from_settings_defaults_are_safe() -> None:
    default = RedactionPolicy.from_settings(None)
    assert default.enabled is True
    assert default.pii_enabled is False
    assert default.extra_patterns == ()

    configured = RedactionPolicy.from_settings(
        {
            "redaction_enabled": False,
            "pii_redaction_enabled": True,
            "redaction_patterns": "TENANT-[0-9]+, BUILD-[0-9]+",
        }
    )
    assert configured.enabled is False
    assert configured.pii_enabled is True
    assert configured.extra_patterns == ("TENANT-[0-9]+", "BUILD-[0-9]+")


# Built from pieces so that no scanner takes this file for a leak.
_ROUTER = "sk-or-" + "v1-9f8e7d6c5b4a39281706f5e4d3c2b1a0"
_PEM_BODY = ["MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj", "AgEAAoIBAQC7VJTUt9Us8cKjMzEfYyjiWA4R4ofp"]
_PEM = "\n".join(
    [
        "-----BEGIN RSA " + "PRIVATE KEY-----",
        *_PEM_BODY,
        "q1w2==",
        "-----END RSA " + "PRIVATE KEY-----",
    ]
)
_AWS = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
_RANDOM = "q7Lk2-Warehouse-93ab"

SHAPES = {
    "dotenv": (f"DB_PASSWORD={_RANDOM}", _RANDOM),
    "quoted dotenv": (f'export OPENAI_API_KEY="{_RANDOM}"', _RANDOM),
    "yaml manifest": (f"  REDIS_AUTH_TOKEN: {_RANDOM}", _RANDOM),
    "aws environment": (f"AWS_SECRET_ACCESS_KEY={_AWS}", _AWS),
    "aws profile": (f"aws_secret_access_key = {_AWS}", _AWS),
    "json": (f'{{"password": "{_RANDOM}"}}', _RANDOM),
    "escaped json": (f'{{\\"client_secret\\": \\"{_RANDOM}\\"}}', _RANDOM),
    "pem": (_PEM, _PEM_BODY[1]),
    "numbered pem": (
        "\n".join(f"{n}\t{line}" for n, line in enumerate(_PEM.split("\n"), 1)),
        _PEM_BODY[1],
    ),
    "cut pem": (_PEM.rsplit("\n", 2)[0], _PEM_BODY[1]),
    "openrouter": (_ROUTER, _ROUTER),
    "gitlab": ("glpat-" + "x1Y2z3A4b5C6d7E8f9G0", "x1Y2z3A4b5C6d7E8f9G0"),
    "google": ("AIza" + "SyA-1234567890abcdefghijklmnopqrstu", "1234567890abcdefghij"),
    "stripe": ("sk_" + "live_4eC39HqLyjWZpL7dK2mN", "4eC39HqLyjWZpL7dK2mN"),
    "url": ("postgres://app:s3cr3tpass@db.internal:5432/x", "s3cr3tpass"),
}


@pytest.mark.parametrize("name", SHAPES)
def test_the_usual_shapes_of_a_secret_are_removed(name: str) -> None:
    text, secret = SHAPES[name]

    result = Redactor().redact(f"output:\n{text}\ndone")

    assert secret not in result.text and result.count >= 1
    assert result.text.startswith("output:\n") and result.text.endswith("\ndone")


ORDINARY_CODE = [
    'DB_PASSWORD = os.environ["DB_PASSWORD"]',
    "DB_PASSWORD=$PASSWORD_FROM_VAULT",
    "API_TOKEN=settings.api_token_v2",
    "MAX_OUTPUT_TOKENS=16000000",
    "REFRESH_TOKEN: Final[str] = load()",
    'const headers = { "access_token": response.accessToken };',
    '{"password": "string", "token": "{{ token }}", "secret": "my-app-secret"}',
    '{"api_key": "OPENAI_API_KEY", "token_type": "Bearer"}',
    "postgresql+asyncpg://majordome_app:majordome_app@127.0.0.1:55432/majordome",
    'url = f"https://{user}:{token}@github.com/{slug}"',
    'if line.startswith("-----BEGIN PRIVATE KEY"):\n    return parse_block_of_the_key(line)',
]


@pytest.mark.parametrize("code", ORDINARY_CODE)
def test_ordinary_source_code_comes_back_unchanged(code: str) -> None:
    assert Redactor().redact(code).text == code


def test_one_huge_output_is_redacted_in_reasonable_time() -> None:
    hostile = ("A_" * 100_000) + ("a." * 100_000) + ('"token' * 20_000) + ("eyJ" * 20_000)
    started = time.monotonic()

    Redactor().redact(hostile + "-----BEGIN PRIVATE KEY-----" + "\n" * 50_000)

    assert time.monotonic() - started < 5
