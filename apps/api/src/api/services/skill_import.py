"""Import a prompt skill from a ``SKILL.md`` document.

``SKILL.md`` is the de-facto portable format for agent skills: YAML front matter carrying
``name`` and ``description``, then the instructions as Markdown. Importing it keeps skills
authored for other agent tools usable here without a conversion step.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import yaml

MAX_SKILL_DOCUMENT_BYTES = 64 * 1024
MAX_SKILL_DESCRIPTION_CHARS = 4000
MAX_YAML_ERROR_CHARS = 500
_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)\Z", re.DOTALL)


class SkillImportError(ValueError):
    """The document is not a valid SKILL.md."""


@dataclass(frozen=True)
class ImportedSkill:
    name: str
    description: str
    body: str


class _NoAliasLoader(yaml.SafeLoader):
    """An alias repeats a whole node: a few hundred bytes of them expand into gigabytes."""

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("aliases are not accepted")
        return super().compose_node(parent, index)


def load_front_matter(text: str) -> object:
    """``text`` (a front matter block) as data; anything unreadable is a :class:`SkillImportError`."""
    try:
        return yaml.load(text, Loader=_NoAliasLoader)
    # Explicit tags make a SafeLoader raise whatever the conversion raises (KeyError for
    # ``!!bool x``, IndexError, AttributeError, OverflowError), besides RecursionError.
    except Exception as err:
        reason = str(err)[:MAX_YAML_ERROR_CHARS]
        raise SkillImportError(f"Front matter is not valid YAML: {reason}") from err


def _text_field(meta: dict[object, object], key: str) -> str:
    value = meta.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SkillImportError(f"Skill '{key}' must be text.")
    return value.strip()


def storable_text(text: str) -> bool:
    """Whether every store takes ``text``: PostgreSQL refuses a NUL and a lone surrogate, which
    a YAML escape can write into an otherwise plain document."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return "\x00" not in text


def parse_skill_markdown(document: str) -> ImportedSkill:
    if len(document.encode("utf-8", "replace")) > MAX_SKILL_DOCUMENT_BYTES:
        raise SkillImportError(f"SKILL.md is larger than {MAX_SKILL_DOCUMENT_BYTES // 1024} KiB.")
    match = _FRONT_MATTER.match(document.lstrip("﻿"))
    if match is None:
        raise SkillImportError("SKILL.md must start with a YAML front matter block (---).")
    meta = load_front_matter(match.group(1))
    if not isinstance(meta, dict):
        raise SkillImportError("Front matter must be a mapping with 'name' and 'description'.")

    name = _text_field(meta, "name")
    if not _NAME_PATTERN.fullmatch(name):
        raise SkillImportError(
            "Skill 'name' is required: letters, digits, '-' or '_', at most 64 characters."
        )
    body = match.group(2).strip()
    if not body:
        raise SkillImportError("SKILL.md has no instructions after the front matter.")
    description = _text_field(meta, "description")[:MAX_SKILL_DESCRIPTION_CHARS]
    if not (storable_text(description) and storable_text(body)):
        raise SkillImportError("SKILL.md holds characters that are not text (such as NUL).")
    return ImportedSkill(name=name, description=description, body=body)
