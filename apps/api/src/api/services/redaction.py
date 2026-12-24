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

Source code passes through here too, so a generic shape only matches a literal value that looks
random, never a name, a type or a call.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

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


def _looks_random(value: str) -> bool:
    """Whether a literal reads as a generated secret rather than a name, a type or a sample."""
    if len(value) < 8 or any(c in value for c in "()[]{}<>$ ") or "..." in value:
        return False
    if re.fullmatch(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)+", value):  # settings.db_password
        return False
    classes = sum(bool(re.search(c, value)) for c in (r"[a-z]", r"[A-Z]", r"\d", r"[^\w.\-/]"))
    return classes >= 3 or (classes >= 2 and len(value) >= 16 and any(c.isdigit() for c in value))


def _looks_like_password(value: str) -> bool:
    """A password inside a URL: the position already says what it is."""
    mixed = bool(re.search(r"\d", value)) and bool(re.search(r"[A-Za-z]", value))
    return _looks_random(value) or (len(value) >= 8 and mixed and not set("${}<>") & set(value))


@dataclass(frozen=True)
class _Rule:
    label: str
    pattern: re.Pattern[str]
    # The group holding the secret (the whole match by default), and the test it must pass.
    part: str | int = 0
    accepts: Callable[[str], bool] | None = None


_KEY_WORDS = r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)"
_PEM_GAP = r"(?:\s|\\[rn])"
# What file and search tools put before each line.
_LINE_NUMBER = r"(?:\d+[\t:|]\s*)?"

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
    _Rule(
        "assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|client[_-]?secret)"
            r"\s*[:=]\s*\S+"
        ),
    ),
    # ``DB_PASSWORD=…`` as dotenv files, ``env`` and manifests write it: the name is kept.
    _Rule(
        "env_secret",
        re.compile(
            r"(?<![A-Z0-9_])[A-Z0-9_]*"
            r"(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|ACCESS_KEY|SECRET_KEY|PRIVATE_KEY)"
            r"(?:=|:[ \t]+)[\"']?(?P<value>[^\s\"'\\]+)"
        ),
        "value",
        _looks_random,
    ),
    # ``"password": "…"``, quotes escaped or not.
    _Rule(
        "quoted_secret",
        re.compile(
            rf"(?i)[\"'][A-Za-z0-9_.-]*{_KEY_WORDS}\\?[\"']\s*:\s*\\?[\"']"
            r"(?P<value>[^\"'\n\\]+)(?=\\?[\"'])"
        ),
        "value",
        _looks_random,
    ),
    _Rule(
        "url_password",
        re.compile(
            r"(?<![A-Za-z0-9+.-])[a-z][a-z0-9+.-]*://[^/\s:@'\"]*:(?P<value>[^/\s@'\"]+)(?=@)"
        ),
        "value",
        _looks_like_password,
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
            rules.extend(_Rule(label, pattern) for label, pattern in _PII_PATTERNS)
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
        """``text`` without the secret values alone: for prose no pattern should rewrite."""
        return self._hide_values(text, [])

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


def _apply(rule: _Rule, text: str, found: list[str]) -> str:
    marker = REDACTION_MARKER.format(label=rule.label)

    def replace(match: re.Match[str]) -> str:
        value = match.group(rule.part)
        if rule.accepts is not None and not rule.accepts(value):
            return match.group(0)
        found.append(value)
        whole, start = match.group(0), match.start()
        return (
            whole[: match.start(rule.part) - start] + marker + whole[match.end(rule.part) - start :]
        )

    return rule.pattern.sub(replace, text)
