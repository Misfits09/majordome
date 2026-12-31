"""Unit tests for the redaction pipeline.

Covers both directions the spec calls out: positive cases remove the secret and record
that a redaction happened, and negative cases leave legitimate content byte-identical so
the pipeline cannot quietly corrupt ordinary tool output.
"""

from __future__ import annotations

import re
import time

import pytest
from api.services.redaction import (
    REDACTION_MARKER,
    RedactionPolicy,
    Redactor,
    fingerprint,
)
from api.turns.held_stream import HeldStream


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
            "redaction_patterns": "TENANT-[0-9]{1,3}\nBUILD-[0-9]+",
        }
    )
    assert configured.enabled is False
    assert configured.pii_enabled is True
    assert configured.extra_patterns == ("TENANT-[0-9]{1,3}", "BUILD-[0-9]+")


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
_BASE64 = "q7Lk2Zp9/Xv4+Tn8RbW1cYd6HsJ0mKfAe3GuQiVoBg="
_HEX = "9f8e7d6c5b4a39281706f5e4d3c2b1a0"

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
    "jwt key": (f"JWT_KEY={_BASE64}", _BASE64),
    "master key": (f"ENCRYPTION_MASTER_KEY={_BASE64}", _BASE64),
    "yaml secret key": (f"  secret_key: {_HEX}", _HEX),
    "secret starting with a slash": (f"DB_PASSWORD=/{_BASE64}", _BASE64),
}


@pytest.mark.parametrize("name", SHAPES)
def test_the_usual_shapes_of_a_secret_are_removed(name: str) -> None:
    text, secret = SHAPES[name]

    result = Redactor().redact(f"output:\n{text}\ndone")

    assert secret not in result.text and result.count >= 1
    assert result.text.startswith("output:\n") and result.text.endswith("\ndone")


# (text, the secret in it): passwords people and generators write, code characters included.
LITERALS = [
    ("password=Pa$$w0rd123", "Pa$$w0rd123"),
    ('password: "Tr0ub4dor$3x"', "Tr0ub4dor$3x"),
    ("client_secret=GQj8Q~a.bcDEF123{456}", "GQj8Q~a.bcDEF123{456}"),
    ("password=P4ss(word<9", "P4ss(word<9"),
    ("password=ab[12]cd!X", "ab[12]cd!X"),
    ("  password: P4ss(word)9!", "P4ss(word)9!"),
    ("password=-Ab%s9{4}x", "-Ab%s9{4}x"),
    ("password=Pa'ss1word", "Pa'ss1word"),
    ("password=my_pass_2024", "my_pass_2024"),
    ("password: my_pass_2024", "my_pass_2024"),
    ("password=correcthorsebattery", "correcthorsebattery"),
    ("app.ini:3:password=correcthorsebattery", "correcthorsebattery"),
    ("mysql --password=correcthorsebattery -u app", "correcthorsebattery"),
    ('connect(user="a", password="hunter2$x")', "hunter2$x"),
    ("user=bob, password=hunter2, host=db", "hunter2"),
    ("MYSQL_ROOT_PASSWORD=rootpass123", "rootpass123"),
    ("DB_PASSWORD: hunter2hunter2", "hunter2hunter2"),
    ("db_password=Xy7kQ9mZpL3x", "Xy7kQ9mZpL3x"),
    ('{"password": "Sup3r$ecret!"}', "Sup3r$ecret!"),
    ('{"password": "rootpass123"}', "rootpass123"),
    ("postgres://app:Pa$$w0rd(1)@db/x", "Pa$$w0rd(1)"),
    # A password that holds "passw", "secret" or "key" before punctuation is not a variable.
    ("password=Passw0rd123, user=admin", "Passw0rd123"),
    ("(user=bob password=MyS3cretKey9)", "MyS3cretKey9"),
    ("password: Passw0rd2024; change it", "Passw0rd2024"),
    ("{password: hunter2secret}", "hunter2secret"),
    ("api_key: sk9Key8a7bQz, region: x", "sk9Key8a7bQz"),
    ("password=Password1, user=a", "Password1"),
    ("password=password123, user=a", "password123"),
    # Nor is one spelt like a variable, where a settings file or a mapping may hold it.
    ("password = adminPassword1", "adminPassword1"),
    ("     3\tpassword = adminPassword1", "adminPassword1"),
    ("app.ini:3:password = adminPassword1", "adminPassword1"),
    ("+password = adminPassword1", "adminPassword1"),
    ("api_key = prodApiKey1", "prodApiKey1"),
    ("Server=db;Password=adminPassword1;", "adminPassword1"),
    ("User(name=bob, password=adminPassword1, id=3)", "adminPassword1"),
    ("{user: admin, password: welcomePassword1}", "welcomePassword1"),
    ("secret = topSecret1;", "topSecret1"),
    ("password=$K7[mQ2xLp9 sent", "$K7[mQ2xLp9"),
    ("password=$K7[mQ2x]Lp9 sent", "$K7[mQ2x]Lp9"),
    ("password=$pa55->w0rd!x sent", "$pa55->w0rd!x"),
    ("DB_PASSWORD=$ecret->pass9", "$ecret->pass9"),
    ("password: $a::b9Q(", "$a::b9Q("),
    ("password=$ecret[a1->b2]", "$ecret[a1->b2]"),
    # An exclamation mark after a name with dots is TypeScript only where nothing else fits.
    ("password=John.Doe!", "John.Doe!"),
    ("password: john.Doe2024!", "john.Doe2024!"),
    ("password=my.Password!", "my.Password!"),
    ("clientSecret: process.envy.Secret9!", "process.envy.Secret9!"),
    ('const secret = process.env.SECRET!||"hunter2$x";', 'process.env.SECRET!||"hunter2$x'),
]


@pytest.mark.parametrize("text, secret", LITERALS)
def test_a_password_written_out_is_removed_and_nothing_around_it(text: str, secret: str) -> None:
    before, after = text.split(secret)

    result = Redactor().redact(f"output:\n{text}\ndone").text

    assert result.startswith(f"output:\n{before}[REDACTED:"), result
    assert result.endswith(f"]{after}\ndone"), result


ORDINARY_CODE = [
    "connect(password=password1)",
    'password=hash("x1y2z3")',
    "password=args[0]",
    "password=$PASSWORD1\npassword=${PASS_1:-x}\npassword=$(vault read x1)",
    'secret = f"cap-{uuid.uuid4().hex}"',
    'password: "Enter 8 characters"\npassword: "<your-password1>"',
    "url: postgres://app:${DB_PASSWORD:-postgres_1x}@db",
    "secret: Optional[Str1]\npassword?: string;",
    "if password==expected1: new_password = newPassword2",
    "connect(\n    user=name,\n    password=credentials\n)",
    'NEXTAUTH_SECRET="generate-a-strong-32-char-secret"',
    '{"password": "^[A-Z0-9]{8,}$"}',
    "password = cfg2->password",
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
    "user.password = form.password",
    "if not password: raise ValueError",
    "def login(user: str, password: str) -> None:",
    "secret = get_secret()\npassword == expected_password",
    'TOKEN="Bearer-Token-1"',
    'CSRF_TOKEN: "X-CSRF-Token-v2"',
    '{"api_key": "OPENAI_API_KEY_V2", "token": "https://a.b/Oauth2/token"}',
    "api_key: OPENAI_API_KEY_V2",
    '{"resetPassword": "/api/v1/reset-password"}',
    '{"password": "#/components/schemas/Password"}',
    '{"secret": "projects/123/secrets/foo"}',
    'TOKEN: "/oauth2/v2.0/token"',
    "password=/run/secrets/db_password_v2",
    "JWT_KEY=settings.jwt_key\nsecret_key: openrouter-api-key\nmaster_key=load_key()",
    "connect(\n    password=password2,\n    secret=secret_v2,\n    api_key=apikey2,\n)",
    "client = Client(api_key=apikey2, timeout=3)",
    "$password = $_POST['password'];\n$secret = $this->secret;",
    "$this->password = $config->dbPassword2;\n$api_key = Config::$keys[$env];\n"
    "    private $secret = $row['secret2'];",
    "this.password = newPassword1;\n  self.password = password2\nconst secret = secretV2",
    "auth.py:7:    password=password2,\n     8\t    api_key=apikey2,\n+    secret=secretV2,",
    "password = user_password2",
    "type Secret = { secret: Uint8Array }",
    "GoogleProvider({\n  clientSecret: process.env.GOOGLE_CLIENT_SECRET!,\n})",
    "const secret = process.env.AUTH_SECRET_V2!;\nAPI_KEY: import.meta.env.VITE_API_KEY!.trim(),",
    "accessToken: session!.accessToken!,\nconst password = this.form.password!;",
]


@pytest.mark.parametrize("code", ORDINARY_CODE)
def test_ordinary_source_code_comes_back_unchanged(code: str) -> None:
    assert Redactor().redact(code).text == code


@pytest.mark.parametrize(
    "token",
    [
        "dop_v1_" + "0123456789abcdef" * 4,
        "shpat_" + "0123456789abcdef" * 2,
    ],
)
def test_a_token_written_like_an_identifier_is_still_redacted(token: str) -> None:
    assert token not in Redactor().redact(f"SHOP_ACCESS_TOKEN={token}").text


@pytest.mark.parametrize("size", [1, 3, 7, 40])
def test_a_secret_streamed_in_pieces_never_comes_out(size: int) -> None:
    redactor = Redactor(values=["blue heron over the marsh"])
    github = "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    text = (
        f"The phrase is blue heron over the marsh, the token {github} and the header "
        f"Bearer {'a1b2c3d4' * 4}.\n{_PEM}\nDone: user.password = form.password"
    )
    stream = HeldStream(redactor)

    pieces = [stream.add(text[i : i + size]) for i in range(0, len(text), size)]
    out = "".join(pieces) + stream.release()

    assert out == redactor.scrub(text)
    for secret in ("heron", github[4:12], "a1b2c3d4", _PEM_BODY[0][:12], _PEM_BODY[1][:12]):
        assert not any(secret in piece for piece in pieces), secret
    assert out.endswith("Done: user.password = form.password")


def test_one_huge_output_is_redacted_in_reasonable_time() -> None:
    hostile = ("A_" * 100_000) + ("a." * 100_000) + ('"token' * 20_000) + ("eyJ" * 20_000)
    hostile += "A1-" * 100_000 + "!"
    started = time.monotonic()

    Redactor().redact(hostile + "-----BEGIN PRIVATE KEY-----" + "\n" * 50_000)
    Redactor().settled(hostile + "-----BEGIN " + "A " * 100_000 + "!")

    assert time.monotonic() - started < 5


def _with_pattern(pattern: str) -> Redactor:
    return Redactor(RedactionPolicy(extra_patterns=(pattern,)))


@pytest.mark.parametrize(
    "pattern", [r"(a+)+$", r"(a|aa)+$", r"(?<!x)(a+)+$", r"(a+)+\1$", r"\b(a+)+$"]
)
@pytest.mark.parametrize("end", ["!", "é!"])
def test_no_expression_can_stall_the_platform(pattern: str, end: str) -> None:
    text = "a" * 40_000 + end
    redactor = _with_pattern(pattern)
    started = time.monotonic()
    shown = redactor.redact(text).text
    redactor.settled(text)
    assert time.monotonic() - started < 5
    # An expression too slow to answer hides the text: it may hold what it was written for.
    assert shown == text or shown.startswith("[withheld")


@pytest.mark.parametrize(
    ("pattern", "secret", "text"),
    [
        (r"\bEMP\d{1,3}\b", "EMP123", "id EMP123."),
        (r"dossier-\w+", "dossier-é8ü", "le dossier-é8ü ici"),
        (r"n°[\d]+", "n°٣٤", "n°٣٤"),
        (r"code=\S+$", "code=q1w2", "code=q1w2\n"),
        (r"(?m)^pin \d+$", "pin 42", "a\npin 42\nb"),
        (r"[]$\w]{4}!", "a]$b!", "x a]$b!"),
        (r"(?<=badge )\d+", "777", "badge 777"),
        (r"(\d)\1{3}", "4444", "x4444"),
        (r"x{0,1500}y{4}", "yyyy", "yyyy"),
        (r"code\s\d{6}", "123456", "code\u00a0123456"),
        (r"code[\s:]\d{6}", "123456", "code\u202f123456"),
        (r"code\S\d{6}", "123456", "codeé123456"),
        (r"\bÉclair-\d+\b", "Éclair-7", "un Éclair-7."),
        (r"\bcafe\b", "cafe", "cafe\u0301"),
        (r"ref\W\d+", "ref§12", "ref§12"),
        (r"ref[\W_]\d+", "ref§12", "ref§12"),
        (r"tok[[-]\d+", "tok[12", "tok[12"),
        (r"ax{,5}b\d", "axxb1", "axxb1"),
        (r"\bpin \d+", "pin 42", "\ud800 pin 42"),
        (r"pin \d+", "pin 42", "\ud800 pin 42"),
    ],
)
def test_expressions_saved_earlier_still_remove_what_they_did(
    pattern: str, secret: str, text: str
) -> None:
    result = _with_pattern(pattern).redact(text)
    assert re.search(pattern, text), "the case itself"
    assert result.count >= 1 and secret not in result.text
