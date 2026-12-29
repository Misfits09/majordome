#!/usr/bin/env python3
"""Generate doc/administer/settings-reference.md from the typed settings registry.

The reference is generated so it can never drift from the code: `tests/unit/test_settings_doc.py`
fails when the committed file differs from this script's output.

    uv run python scripts/generate_settings_reference.py          # rewrite the file
    uv run python scripts/generate_settings_reference.py --check  # exit 1 if out of date
"""

from __future__ import annotations

import sys
from pathlib import Path

from config_engine.registry import REGISTRY, SettingSpec

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "doc" / "administer" / "settings-reference.md"

DOMAIN_TITLES = {
    "general": "General",
    "models": "Models",
    "budgets": "Turn and task limits",
    "sandboxes": "Sandboxes",
    "github": "Git & GitHub",
    "mcp": "MCP policy",
    "slack": "Slack",
    "chat": "Teams, Mattermost and Discord",
    "governance": "Governance & data controls",
    "memory": "Long-term memory",
    "access": "Access (capabilities by role)",
    "user_preferences": "Member preferences",
}
POLICY_LABEL = {
    "instance": "Operator (environment)",
    "org": "Organization",
    "org_default": "Org default, member override",
    "member": "Member",
}


def _policy(spec: SettingSpec) -> str:
    label = POLICY_LABEL[spec.policy]
    if spec.policy == "org_default" and not spec.member_override:
        label = "Org default, Slack bot override"
    if spec.ceiling:
        label += " (ceiling: may only be lowered)"
    if spec.env and spec.policy != "instance":
        label += f"; operator default `{spec.env[0]}`"
    return label


def _default(spec: SettingSpec) -> str:
    if spec.default is None:
        return "unset"
    if spec.default == "" or spec.default == []:
        return "empty"
    return f"`{spec.default}`"


def _constraint(spec: SettingSpec) -> str:
    if spec.choices:
        return " / ".join(f"`{c}`" for c in spec.choices)
    bounds = [
        f"{label} {value:g}"
        for label, value in (("min", spec.minimum), ("max", spec.maximum))
        if value is not None
    ]
    return ", ".join(bounds) if bounds else spec.kind


def _mdx_safe(text: str) -> str:
    """Braces start expressions in MDX; escape them in prose."""
    return text.replace("{", "\\{").replace("}", "\\}")


def render() -> str:
    lines = [
        "---",
        "title: Settings reference",
        'description: "Every setting, who decides it, its default and what it changes."',
        "---",
        "",
        "> Generated from the typed registry in `packages/config-engine/src/config_engine/registry.py` "
        "by `scripts/generate_settings_reference.py`. Do not edit by hand.",
        "",
        "Every setting declares who decides it (**Policy**), its type, its default and the "
        "runtime file that reads it. *Operator* settings come from the environment and are "
        "read-only in the product. *Organization* settings are edited by administrators at "
        "`PUT /v1/admin/settings/{domain}`; *Member* settings at `PUT /v1/settings/{domain}`. "
        "*Org default* settings may be changed by members, sessions and agents (or, where "
        "noted, a Slack bot) unless an administrator **locks** them. A *ceiling* lets those "
        "levels lower a number but never raise it, and an *operator default* is an environment "
        "variable used under the organization's value. Unknown keys, wrong-policy writes and "
        "out-of-range values are rejected with `422`.",
        "",
    ]
    for domain, specs in REGISTRY.items():
        lines += [f"## {DOMAIN_TITLES.get(domain, domain)} (`{domain}`)", ""]
        lines += [
            "| Setting | Policy | Type / values | Default | Description |",
            "| :-- | :-- | :-- | :-- | :-- |",
        ]
        for spec in specs.values():
            name = f"`{spec.key}`" + (" *(deprecated)*" if spec.deprecated else "")
            lines.append(
                f"| {name} | {_policy(spec)} | {_constraint(spec)} | "
                f"{_default(spec)} | {_mdx_safe(spec.description)} |"
            )
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def main() -> int:
    content = render()
    if "--check" in sys.argv:
        return 0 if OUTPUT.exists() and OUTPUT.read_text() == content else 1
    OUTPUT.write_text(content)
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
