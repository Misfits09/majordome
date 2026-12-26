"""Redaction pipeline for sensitive data crossing prompts, logs and Slack.

The pipeline scrubs a value in place and reports *how many* spans it replaced, so a
caller can always record that redaction occurred without ever storing the removed
value. It is deliberately independent of :mod:`api.services.memory`'s secret guard:
that guard *refuses* a write that looks like a credential, whereas this pipeline
rewrites the text and must keep the surrounding content usable.

Two kinds of removal exist:

* **exact values** — the secret variables the platform put in the session's commands. Always
  removed, whatever the organization's policy: the platform promises the model never sees them.
* **patterns** — best effort. Secret patterns (API keys, JWTs, private keys, credentials in
  dotenv, JSON and URL shapes) are active whenever redaction is enabled, because leaking a
  credential is never benign. PII patterns and org regexes are disabled by default.

Source code passes through here too, so a generic shape (a value given away by the name beside
it) only matches a literal that looks like a secret, never a name, a type or a call. The model's
own prose gets :meth:`Redactor.scrub`, which leaves the generic shapes out altogether.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from agent_core.argument_redaction import redact_value
from config_engine.crypto import CredentialCipher

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_FINGERPRINTS_PER_REDACTION",
    "MIN_SECRET_VALUE_CHARS",
    "REDACTION_MARKER",
    "RedactionPolicy",
    "RedactionResult",
    "Redactor",
    "fingerprint",
]

# One marker shape for every replacement so a reader can see *that* a span was removed
# and which family it belonged to, without a per-pattern vocabulary to learn.
REDACTION_MARKER = "[REDACTED:{label}]"

# A single tool result can hold thousands of matches; the audit row only needs enough
# fingerprints to correlate the event, so the list is bounded.
MAX_FINGERPRINTS_PER_REDACTION = 8

# Shorter secret values are left alone: removing every "1234" would rewrite ordinary text.
MIN_SECRET_VALUE_CHARS = 6
# A line of a multi-line secret is removed on its own (live output is redacted line by line) only
# when it is long enough not to be a line any file holds.
_MIN_SECRET_LINE_CHARS = 20
EXACT_VALUE_LABEL = "secret_variable"


# ``settings.db_password``, ``OPENAI_API_KEY_V2``, ``api_key_v2``, ``https://…``: what code and
# configuration write where a secret would go.
_REFERENCE = re.compile(
    r"[A-Za-z_]\w*+(?:\.[A-Za-z_]\w*+)++"
    # Short segments only: ``dop_v1_<64 hex>`` is a token, not a name.
    r"|[A-Z0-9]{1,20}+(?:_[A-Z0-9]{1,20}+)++"
    r"|[a-z]{1,20}+(?:_[a-z0-9]{1,20}+)++"
    r"|[a-z][a-z0-9+.-]*+://\S*"
)
# ``/api/v1/reset-password``, ``#/components/schemas/Password``, ``projects/123/secrets/db``:
# where something is, not the thing. Every segment is made of words or numbers, which the slashes
# of a base64 secret do not give.
_PATH_WORD = r"(?>(?:[a-z]+|[A-Z][a-z]+)(?:[A-Z][a-z]+)*+\d{0,2}|[A-Z]+\d{0,2}|\d+)"
_SEGMENT = rf"(?:{_PATH_WORD}(?:[-_.:]{_PATH_WORD})*+|\{{\w+\}})"
_PATH = re.compile(
    rf"(?:(?:#|\.{{1,2}})?/{_SEGMENT}(?:/{_SEGMENT})*+|{_SEGMENT}(?:/{_SEGMENT}){{2,}}+)/?"
)
# ``X-CSRF-Token-v2``: a header, key or sample name, made of words and short numbers.
_WORD = r"(?>[A-Z]?[a-z]+\d{0,2}|[A-Z]+\d{0,2}|\d{1,4})"
_WORD_NAME = re.compile(rf"{_WORD}(?:[-_.]{_WORD})++")
# ``my_pass_2024``: a year or a longer number ends passwords, hardly ever names.
_NUMBERED = re.compile(r"[a-z]\w*_\d{4,}")
# ``userToken1``: a variable in the usual spelling of JavaScript and Java.
_CAMEL_NAME = re.compile(r"[A-Za-z][a-z]+(?:[A-Z][a-z]+)*+\d{0,2}")
_SECRET_WORD = re.compile(r"(?i)passw|secret|token|key")
# ``password2``, ``newSecret``, ``secret_v2``: how a variable is spelt. It starts with a small
# letter and holds at most one digit, at its end, unlike ``Passw0rd123`` or ``hunter2secret``.
# People choose passwords such as ``adminPassword1`` too: spelling alone proves nothing.
_VARIABLE_SPELLING = re.compile(r"[a-z_][A-Za-z_]{0,40}+\d?")
_VERSION = re.compile(r"_?[Vv]?\d$")
# What only code writes before the name it assigns to.
_CODE_LEAD = re.compile(r"(?:.*\b(?:this|self|cls)\.|(?:export )?(?:const|let|var|val) )$")
# ``connect(``, ``Client(timeout=3, ``: inside a call, where ``name=value`` hands a variable on.
_CALL_LEAD = re.compile(r".*\w\([^()]*$")
# ``Uint8Array``, ``SHA256``: a type, where a type annotation stands.
_TYPE_NAME = re.compile(r"(?:U?[Ii]nt|Float|BigU?[Ii]nt)\d{1,3}(?:Clamped)?(?:Array)?|SHA\d{3}")

# What is filled in when the text is used: ``$NAME``, ``${NAME}``, ``$(command)``, ``{{ name }}``,
# ``{name}``, ``<your-password>``, ``%(name)s``; and the pattern a secret must match.
_TEMPLATE = re.compile(
    r"^\$(?:[A-Za-z_]\w*$|[{(])|\$\{\w[^{}]*\}|\$\([^()]*\)|^\{\{|^\{[A-Za-z_][^{}]*\}|\{0?\}"
    r"|^<[^<>]*>?$|%\(\w+\)s|\.\.\.|\[(?:A-Z|a-z|0-9)|\[REDACTED:"
)
# PHP's ``$row['password']``, ``$this->secret``, ``$Config::KEY``: a whole index or member.
# Passwords hold the same signs, so it counts only after PHP's own ``$password =`` or
# ``->password =``, which no settings file writes.
_PHP_VALUE = re.compile(
    r"\$[A-Za-z_]\w*(?:\[(?:[\"']|\$?\w+(?:->\w+)*+\](?:$|[\[)]|->|::))"
    r"|(?:(?:->|::)\$?[A-Za-z_]\w*)++(?:$|[(\[]))"
)
_PHP_LEADS = ("$", "->")
# ``process.env.CLIENT_SECRET!``, ``session.accessToken!``: TypeScript's "this is not null".
_NOT_NULL_ENV = re.compile(r"(?:process|import\.meta)\.env\.\w+!(?:\.\w+|\(\))*+")
_NOT_NULL_MEMBER = re.compile(r"[A-Za-z_]\w*(?:!?\.[A-Za-z_]\w*)*!?\.(?P<member>[a-z_]\w*)!")
# ``load(…``, ``args[0``, ``Final[str``, ``user->password``, ``[first, …``: code that yields a value.
_EXPRESSION = re.compile(r"[!*&+-]*(?:[(\[{<]|[A-Za-z_][\w.]*(?:\?\.|->|::|[(\[{<\"'`]))")
# ``P4ss(word)9``: no code goes on with a letter right after a bracket it closed.
_NOT_AN_EXPRESSION = re.compile(r"[A-Za-z_][^)\]}]*[)\]}][\w$@#~^]")
# What may precede a setting on its line: a listing's file name and number, ``export``.
_LISTING_LEAD = r"(?:[^\s:]+:)?(?: *\d+[\t:|] ?)?[+-]?"
_LISTING = re.compile(rf"^{_LISTING_LEAD}")
_LINE_LEAD = re.compile(rf"{_LISTING_LEAD}(?:export )?")
MAX_LINE_LEAD_CHARS = 200


def _looks_random(value: str) -> bool:
    """Whether a literal reads as a generated secret rather than a name, a type or a sample."""
    if len(value) < 8 or " " in value:
        return False
    if _REFERENCE.fullmatch(value) or _WORD_NAME.fullmatch(value) or _PATH.fullmatch(value):
        return False
    classes = sum(bool(re.search(c, value)) for c in (r"[a-z]", r"[A-Z]", r"\d", r"[^\w.\-/]"))
    return classes >= 3 or (classes >= 2 and len(value) >= 16 and any(c.isdigit() for c in value))


def _mixed(value: str) -> bool:
    return bool(re.search(r"\d", value)) and bool(re.search(r"[A-Za-z]", value))


def _is_code(match: re.Match[str], *, setting: bool = False) -> bool:
    """Whether the value is computed or filled in later. Characters such as ``$`` or ``(`` are not
    enough to tell: generated passwords are full of them."""
    value = match["value"]
    if _TEMPLATE.search(value) or (not match["quote"] and _NOT_NULL_ENV.fullmatch(value)):
        return True
    before = match.string[max(0, match.start() - 2) : match.start()]
    if before.endswith(_PHP_LEADS) and _PHP_VALUE.match(value):
        return True
    if match["quote"] or _NOT_AN_EXPRESSION.match(value) or not _EXPRESSION.match(value):
        return False
    # ``password=P4ss(word`` is a setting; an expression closes its brackets or goes on in quotes.
    return not setting or value[-1] in ")]}>" or match.string[match.end() :][:1] in ("'", '"')


def _plain_name(name: str) -> str:
    return name.lower().replace("_", "").replace("-", "")


def _line_before(match: re.Match[str]) -> str | None:
    """What precedes the match on its line; None when the line is too long to tell."""
    before = match.string[max(0, match.start() - MAX_LINE_LEAD_CHARS) : match.start()]
    _, newline, lead = before.rpartition("\n")
    return None if not newline and len(before) == MAX_LINE_LEAD_CHARS else lead


def _is_setting(match: re.Match[str]) -> bool:
    """``name=value`` alone on its line, or a ``--name=value`` option: configuration, whose value
    is written out, where the same words inside a call would name a variable."""
    if match["quote"] or match["sep"] != "=":
        return False
    if match["name"].startswith("--"):
        return True
    lead = _line_before(match)
    ends_line = match.string[match.end() :][:1] in ("", "\n", "\r")
    return lead is not None and ends_line and bool(_LINE_LEAD.fullmatch(lead))


def _names_a_variable(match: re.Match[str], value: str) -> bool:
    """``this.password = password2``, ``connect(api_key=apikey2, …)``: a variable handed on.

    Only where the text around it can be nothing but code: ``password = adminPassword1`` in a
    settings file, a connection string or a YAML mapping reads the same and is a password.
    """
    if _TYPE_NAME.fullmatch(value):
        return True
    if not_null := _NOT_NULL_MEMBER.fullmatch(value):
        return _plain_name(not_null["member"]) == _plain_name(match["name"])
    lead = _line_before(match)
    if lead is None or not _VARIABLE_SPELLING.fullmatch(value):
        return False
    code = _LISTING.sub("", lead, count=1).lstrip()
    if _CODE_LEAD.fullmatch(code):
        return True
    # An argument, on a line of its own or inside a call. ``User(name=bob, password=…)`` is also
    # how objects are logged, so the value must be the very name it is given to.
    rest = match.string[match.end() :][:2]
    own_line = lead[-1:].isspace() and not code and rest[:1] == "," and rest[1:] in ("", "\n", "\r")
    if match["sep"] != "=" or not (own_line or (rest[:1] == "," and _CALL_LEAD.fullmatch(code))):
        return False
    return _plain_name(_VERSION.sub("", value)) == _plain_name(match["name"])


def _assigns_a_literal(match: re.Match[str]) -> bool:
    """Whether what follows ``password =`` is a secret written out, not code that yields one."""
    # A sentence is judged on its first word: a label or a message is not a secret.
    value = match["value"].split(" ", 1)[0]
    setting = _is_setting(match)
    prefixed = bool(match["prefix"].strip("-"))
    if len(value) < 6 or _is_code(match, setting=setting) or _PATH.fullmatch(value):
        return False
    if not _NUMBERED.fullmatch(value):
        # ``NEXTAUTH_SECRET=generate-32-chars``: longer names also hold samples and names.
        if _REFERENCE.fullmatch(value) or (prefixed and _WORD_NAME.fullmatch(value)):
            return False
        if not match["quote"] and not setting and _names_a_variable(match, value):
            return False
    if setting and not prefixed and len(value) >= 8 and not _SECRET_WORD.search(value):
        return True
    if not setting and not match["quote"]:
        if value.isidentifier() and match.string[match.end() :][:1] == ")":
            return _looks_random(value) and not _CAMEL_NAME.fullmatch(value)
        # ``new_password = newPassword2``
        if prefixed and _CAMEL_NAME.fullmatch(value):
            return False
    return _mixed(value) or (value.isdigit() and len(value) >= 8) or _looks_random(value)


def _is_secret_value(match: re.Match[str]) -> bool:
    """A value named by a dotenv, manifest or JSON key: a password by its key alone, anything
    else (tokens and keys also count and point at things) only when it looks generated."""
    value = match["value"]
    if _is_code(match) or _PATH.fullmatch(value):
        return False
    if _looks_random(value):
        return True
    named = "passw" in match["name"].lower() and len(value) >= 8 and " " not in value
    return named and _mixed(value) and not _REFERENCE.fullmatch(value)


def _is_url_password(match: re.Match[str]) -> bool:
    """A password inside a URL: the position already says what it is."""
    value = match["value"]
    if _TEMPLATE.search(value) or set("{}<>") & set(value):
        return False
    return _looks_random(value) or (len(value) >= 8 and _mixed(value))


@dataclass(frozen=True)
class _Rule:
    label: str
    pattern: re.Pattern[str]
    # The group holding the secret (the whole match by default), and the test it must pass.
    part: str | int = 0
    accepts: Callable[[re.Match[str]], bool] | None = None
    # Also applied to prose: the match is a credential by its own format.
    prose: bool = True


# A private key whose END line has not arrived: header, body and part of the closing line only.
_OPEN_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z ]*+(?:-----)?[A-Za-z0-9+/=\s\\]*+(?:-{1,5}(?:E|EN|END[A-Z ]*+-{0,4})?)?"
)
MAX_HELD_CHARS = 16_000
_KEY_WORDS = r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)"
_PEM_GAP = r"(?:\s|\\[rn])"
# What file and search tools put before each line.
_LINE_NUMBER = r"(?:\d+[\t:|]\s*|-(?!----))?"

# A value in quotes (escaped or not), to its closing quote or the end of the line.
_TO_QUOTE = r"(?:(?!(?P=quote))(?:\\.|[^\n\\]))++"
_QUOTED_VALUE = rf"(?P<quote>\\?[\"'`])(?P<value>{_TO_QUOTE})"
# The same, or a bare value: up to a space or a quote, without the brackets and punctuation of
# the code around it (``connect(password=x)``), but with a pair of brackets of its own.
_VALUE = (
    r"(?:[rRbBuU]{1,2}(?=[\"']))?"
    rf"(?P<quote>\\?[\"'`])?(?P<value>(?(quote){_TO_QUOTE}"
    r"|(?:[^\s\"'`\\()\[\]{},;]|\([^\s\"'`()]*\)|\[[^\s\"'`\[\]]*\]|\{[^\s\"'`{}]*\}|[(\[{]"
    r"|[)\]},;](?![)\]},;]{0,8}(?:[\s\"'`\\]|$))|[\"'`](?=[\w$!@#%&])|\\(?![nrt\"'`]))++))"
)

# Built-in secret detectors: well-known credential prefixes and the usual shapes a credential is
# written in. Not exhaustive, and documented as such; an organisation can add its own patterns.
_SECRET_RULES: tuple[_Rule, ...] = (
    _Rule(
        "private_key",
        re.compile(
            # The block with its body, or what is there of it when the output was cut.
            r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
            rf"(?:{_PEM_GAP}++{_LINE_NUMBER}"
            r"(?:[A-Za-z0-9+/=]{16,}+|(?:Proc-Type|DEK-Info|Comment|Version):[^\n\\]*+))*+"
            rf"(?:(?:{_PEM_GAP}++{_LINE_NUMBER}[A-Za-z0-9+/=]*+)*?{_PEM_GAP}*+{_LINE_NUMBER}"
            r"-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----)?"
        ),
    ),
    _Rule("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    _Rule(
        "aws_secret_key",
        re.compile(r"(?i)aws_secret_access_key[\"']?\s*[:=]\s*[\"']?(?P<value>[A-Za-z0-9/+=]{40})"),
        "value",
    ),
    _Rule("github_token", re.compile(r"\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{20,}\b")),
    _Rule("gitlab_token", re.compile(r"\bgl(?:pat|ptt|dt|rt|soat)-[A-Za-z0-9_-]{20,}")),
    _Rule("google_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}|\bya29\.[0-9A-Za-z_-]{20,}")),
    _Rule("google_secret", re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{20,}")),
    _Rule(
        "stripe_key",
        re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}|\bwhsec_[0-9A-Za-z]{24,}"),
    ),
    _Rule("openai_key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    # Anthropic keys and subscription tokens (``claude setup-token``), OpenAI project and
    # service keys, Majordome runner tokens: hyphenated, so the plain ``sk-`` form misses them.
    _Rule("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    _Rule("openai_project_key", re.compile(r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}")),
    _Rule("openrouter_key", re.compile(r"\bsk-or-v1-[A-Za-z0-9]{20,}")),
    _Rule("majordome_runner_token", re.compile(r"\brcrun_[A-Za-z0-9_.-]{20,}")),
    _Rule("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b|\bxapp-[A-Za-z0-9-]{20,}")),
    _Rule("package_token", re.compile(r"\b(?:npm|hf)_[A-Za-z0-9]{30,}")),
    _Rule(
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    # ``db_password = …``, ``--password=…``, ``clientSecret: "…"``: the name is kept.
    _Rule(
        "assignment",
        re.compile(
            r"(?i)(?<![\w-])(?P<name>(?P<prefix>[\w-]*)"
            r"(?:password|passwd|secret|api[_-]?key|access[_-]?token|client[_-]?secret))"
            rf"(?P<sep>\s*(?::=|=(?![=>])|:(?![=+?-]))\s*){_VALUE}"
        ),
        "value",
        _assigns_a_literal,
        prose=False,
    ),
    # ``DB_PASSWORD=…`` as dotenv files, ``env`` and manifests write it.
    _Rule(
        "env_secret",
        re.compile(
            r"(?<![A-Za-z0-9_])(?P<name>[A-Z0-9_]*"
            r"(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|ACCESS_KEY|SECRET_KEY|PRIVATE_KEY"
            r"|MASTER_KEY|JWT_KEY)|[a-z0-9_]*(?:secret_key|master_key|jwt_key))"
            rf"(?:=|:[ \t]+){_VALUE}"
        ),
        "value",
        _is_secret_value,
        prose=False,
    ),
    # ``"password": "…"``, quotes escaped or not.
    _Rule(
        "quoted_secret",
        re.compile(
            rf"(?i)[\"'](?P<name>[A-Za-z0-9_.-]*{_KEY_WORDS})\\?[\"']\s*:\s*{_QUOTED_VALUE}"
        ),
        "value",
        _is_secret_value,
        prose=False,
    ),
    _Rule(
        "url_password",
        re.compile(
            r"(?<![A-Za-z0-9+.-])[a-z][a-z0-9+.-]*://[^/\s:@'\"]*:(?P<value>[^/\s@'\"]+)(?=@)"
        ),
        "value",
        _is_url_password,
    ),
    _Rule("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{20,}")),
)

# PII detectors kept separate because the spec ships them off by default: a false
# positive here silently destroys legitimate prose, which is worse than a rare miss.
_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"\b[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,}\b")),
    ("phone", re.compile(r"\b\+?\d[\d\s().-]{7,}\d\b")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
)


def fingerprint(value: str) -> str:
    """A correlation token for a redacted value that never reveals the full value."""
    return CredentialCipher.fingerprint(value)


@dataclass(frozen=True)
class RedactionPolicy:
    """Per-organisation redaction configuration.

    Defaults are safe out of the box: secret scrubbing on, PII and custom regexes off.
    """

    enabled: bool = True
    pii_enabled: bool = False
    extra_patterns: tuple[str, ...] = ()

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any] | None) -> RedactionPolicy:
        """Build a policy from an org ``governance`` settings mapping.

        Malformed keys are ignored rather than raising: a settings typo must degrade to
        the safe default, never break the turn path.
        """
        source = settings or {}
        raw_extra = source.get("redaction_patterns")
        extra: tuple[str, ...] = ()
        if isinstance(raw_extra, str):
            extra = tuple(part.strip() for part in raw_extra.split(",") if part.strip())
        elif isinstance(raw_extra, Sequence):
            extra = tuple(str(item).strip() for item in raw_extra if str(item).strip())
        return cls(
            enabled=bool(source.get("redaction_enabled", True)),
            pii_enabled=bool(source.get("pii_redaction_enabled", False)),
            extra_patterns=extra,
        )


@dataclass(frozen=True)
class RedactionResult:
    """The scrubbed text plus evidence of what was removed."""

    text: str
    count: int
    fingerprints: tuple[str, ...] = field(default_factory=tuple)

    @property
    def applied(self) -> bool:
        return self.count > 0


def _exact_forms(values: Iterable[str]) -> tuple[str, ...]:
    """Each secret value as output may show it, longest first so a part never hides the whole."""
    forms: set[str] = set()
    for value in values:
        forms.add(value.strip())
        forms.add(json.dumps(value.strip())[1:-1])
        forms.update(
            line.strip()
            for line in value.splitlines()
            if len(line.strip()) >= _MIN_SECRET_LINE_CHARS
        )
    kept = (form for form in forms if len(form) >= MIN_SECRET_VALUE_CHARS)
    return tuple(sorted(kept, key=len, reverse=True))


def _compile_extra(patterns: Sequence[str]) -> tuple[_Rule, ...]:
    compiled: list[_Rule] = []
    for pattern in patterns:
        try:
            compiled.append(_Rule("org", re.compile(pattern)))
        except re.error as err:
            # An org-supplied regex must never break the redaction path: drop it, keep
            # the built-in families working, and make the failure visible in logs.
            logger.warning("Ignoring invalid org redaction pattern %r: %s", pattern, err)
    return tuple(compiled)


class Redactor:
    """Applies a :class:`RedactionPolicy`, and removes the session's secret values."""

    def __init__(self, policy: RedactionPolicy | None = None, values: Iterable[str] = ()) -> None:
        self._policy = policy or RedactionPolicy()
        rules = list(_SECRET_RULES)
        if self._policy.pii_enabled:
            rules.extend(_Rule(label, pattern, prose=False) for label, pattern in _PII_PATTERNS)
        rules.extend(_compile_extra(self._policy.extra_patterns))
        self._rules = tuple(rules)
        self._values = _exact_forms(values)

    @property
    def policy(self) -> RedactionPolicy:
        return self._policy

    def protect(self, values: Iterable[str]) -> None:
        """Also remove these exact values from everything redacted from now on."""
        self._values = _exact_forms((*self._values, *values))

    def hide(self, text: str) -> str:
        """``text`` without the secret values alone: for content no pattern should rewrite."""
        return self._hide_values(text, [])

    def scrub(self, text: str) -> str:
        """``text`` without the secret values and recognised credentials: what the model wrote
        itself (prose, diffs), where a generic shape would rewrite its code."""
        redacted = self._hide_values(text, [])
        if self._policy.enabled:
            for rule in self._rules:
                if rule.prose:
                    redacted = _apply(rule, redacted, [])
        return redacted

    def scrub_value(self, value: Any) -> Any:
        """``value`` (decoded JSON) with every string in it scrubbed."""
        return redact_value(value, self.scrub)

    def settled(self, text: str) -> int:
        """How much of a text still being streamed can be scrubbed now: what follows may be the
        start of a secret that the next chunk finishes."""
        cut = len(text)
        for value in self._values:
            cut = min(cut, _begun(text, value))
        if self._policy.enabled:
            cut = min(cut, _open_credential(text))
        # Never split what is already whole.
        spans = [m.span() for v in self._values for m in re.finditer(re.escape(v), text)]
        if self._policy.enabled:
            spans += [
                m.span() for rule in self._rules if rule.prose for m in rule.pattern.finditer(text)
            ]
        for start, end in sorted(spans, reverse=True):
            if start < cut < end:
                cut = start
        # Something that long with no end in sight is not a credential: let it through.
        return len(text) if len(text) - cut > MAX_HELD_CHARS else cut

    def _hide_values(self, text: str, found: list[str]) -> str:
        marker = REDACTION_MARKER.format(label=EXACT_VALUE_LABEL)
        for value in self._values:
            if count := text.count(value):
                found.extend([value] * count)
                text = text.replace(value, marker)
        return text

    def redact(self, text: str | None) -> RedactionResult:
        """Replace every sensitive span and report the count and correlation tokens."""
        if not text:
            return RedactionResult(text="", count=0)
        found: list[str] = []
        redacted = self._hide_values(text, found)
        if self._policy.enabled:
            for rule in self._rules:
                redacted = _apply(rule, redacted, found)
        tokens: list[str] = []
        for value in found:
            if len(tokens) >= MAX_FINGERPRINTS_PER_REDACTION:
                break
            if (token := fingerprint(value)) not in tokens:
                tokens.append(token)
        return RedactionResult(text=redacted, count=len(found), fingerprints=tuple(tokens))

    def redact_text(self, text: str) -> tuple[str, int]:
        """Adapter matching the ``(text, count)`` redactor hook the memory service takes."""
        result = self.redact(text)
        return result.text, result.count


def _begun(text: str, value: str) -> int:
    """Where ``text`` ends with the first characters of ``value``, else its length."""
    start = text.find(value[0], max(0, len(text) - len(value) + 1))
    while start != -1:
        if value.startswith(text[start:]):
            return start
        start = text.find(value[0], start + 1)
    return len(text)


def _open_credential(text: str) -> int:
    """Where a credential that may still be growing starts: the last run of token characters
    (with the ``Bearer`` before it), or a private key block with no end yet."""
    cut = len(text)
    while cut and "!" <= text[cut - 1] <= "~":
        cut -= 1
    if bearer := re.search(r"(?i)\bbearer\s+$", text[max(0, cut - 20) : cut]):
        cut -= len(bearer.group(0))
    begin = text.rfind("-----BEGIN ")
    if begin != -1 and _OPEN_KEY_BLOCK.fullmatch(text, begin):
        cut = min(cut, begin)
    return cut


def _apply(rule: _Rule, text: str, found: list[str]) -> str:
    marker = REDACTION_MARKER.format(label=rule.label)

    def replace(match: re.Match[str]) -> str:
        value = match.group(rule.part)
        if rule.accepts is not None and not rule.accepts(match):
            return match.group(0)
        found.append(value)
        whole, start = match.group(0), match.start()
        return (
            whole[: match.start(rule.part) - start] + marker + whole[match.end(rule.part) - start :]
        )

    return rule.pattern.sub(replace, text)
