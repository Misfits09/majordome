#!/usr/bin/env python3
"""Checks that keep the user documentation site honest.

* every page is in the navigation and every navigation entry exists;
* no page links into ``dev/`` (developer documentation is not part of the site);
* none of the retired concepts or old paths survive in a page;
* the defaults the site states match the code, and every environment variable the code reads is documented;
* every page's front matter is valid YAML (the site refuses to deploy otherwise);
* every file a README or a developer document names exists.

Run it with ``uv run python scripts/check_docs.py``; ``tests/unit/test_docs_site.py`` runs it in CI.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "doc"
GENERATED = {"api/rest.md"}

# Phrases that describe things the product no longer does, or paths that moved.
RETIRED = (
    "repository picker",
    "repository-first",
    "/majordome session",
    "mint.json",
    "getting-started/",
    "deployment-and-ops/",
    "api-reference/",
    "architecture/",
)
_LINK = re.compile(r"\]\(([^)\s]+)\)")


def navigation_pages() -> list[str]:
    config = json.loads((DOC / "docs.json").read_text(encoding="utf-8"))
    pages: list[str] = []
    for tab in config["navigation"]["tabs"]:
        for group in tab["groups"]:
            pages.extend(group["pages"])
    return pages


def site_pages() -> set[str]:
    return {
        str(p.relative_to(DOC).with_suffix(""))
        for p in DOC.rglob("*.md")
        if "assets" not in p.relative_to(DOC).parts
    }


def check_navigation() -> list[str]:
    nav, pages = set(navigation_pages()), site_pages()
    problems = [f"navigation entry without a page: {name}" for name in sorted(nav - pages)]
    problems += [f"page missing from the navigation: {name}" for name in sorted(pages - nav)]
    return problems


def check_no_links_into_dev() -> list[str]:
    problems = []
    for page in DOC.rglob("*.md"):
        for target in _LINK.findall(page.read_text(encoding="utf-8")):
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            resolved = (
                (page.parent / target.split("#")[0]).resolve()
                if not target.startswith("/")
                else None
            )
            if (
                "/dev/" in f"/{target}"
                or target.startswith("dev/")
                or (resolved is not None and ROOT / "dev" in resolved.parents)
            ):
                problems.append(f"{page.relative_to(ROOT)} links into dev/: {target}")
    return problems


def check_retired_phrases() -> list[str]:
    problems = []
    for page in DOC.rglob("*.md"):
        relative = str(page.relative_to(DOC))
        if relative in GENERATED:
            continue
        text = page.read_text(encoding="utf-8").lower()
        problems += [
            f"{page.relative_to(ROOT)} mentions retired '{phrase}'"
            for phrase in RETIRED
            if phrase in text
        ]
    return problems


def _documented_default(variable: str) -> str | None:
    text = (DOC / "install" / "configuration.md").read_text(encoding="utf-8")
    match = re.search(rf"\|\s*`{variable}`\s*\|[^|]*\|\s*`([^`]*)`\s*\|", text)
    return match.group(1) if match else None


def check_defaults() -> list[str]:
    sys.path.insert(0, str(ROOT))
    from api.services.metrics import DEFAULT_GLOBAL_CONCURRENCY_LIMIT
    from config_engine.registry import DEFAULT_SANDBOX_IMAGE

    from specifications.interfaces.agent import DEFAULT_MAX_TURNS

    expected = {
        "MAJORDOME_DEFAULT_SANDBOX_IMAGE": DEFAULT_SANDBOX_IMAGE,
        "MAJORDOME_GLOBAL_CONCURRENCY_LIMIT": str(DEFAULT_GLOBAL_CONCURRENCY_LIMIT),
        "AGENT_MAX_TURNS": str(DEFAULT_MAX_TURNS),
    }
    problems = []
    for variable, value in expected.items():
        documented = _documented_default(variable)
        if documented is None:
            problems.append(f"install/configuration.md does not document {variable}")
        elif documented != value:
            problems.append(f"{variable}: the site says `{documented}`, the code says `{value}`")
    return problems


def _table_rows(page: str) -> list[list[str]]:
    rows = []
    for line in (DOC / page).read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
        if len(cells) >= 3 and cells[0].startswith("`"):
            rows.append(cells)
    return rows


def _comparable(value: object) -> str:
    """`1800`, `1800.0` and `"1800"` are one default; so are an empty string, list and object."""
    text = "" if value in (None, [], {}) else str(value).strip().strip('"').lower()
    if text in ("[]", "{}"):
        return ""
    try:
        return str(float(text))
    except ValueError:
        return text


def _defaults_in_code() -> dict[str, set[str]]:
    """The literal defaults of ``os.getenv(NAME, default)`` and ``os.getenv(NAME) or default``."""
    found: dict[str, set[str]] = {}
    for root in ("apps/api/src", "packages"):
        for source in (ROOT / root).rglob("*.py"):
            if "tests" in source.parts:
                continue
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
                call, default = node, None
                if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
                    call, default = node.values[0], node.values[1]
                if not isinstance(call, ast.Call) or ast.unparse(call.func) not in (
                    "os.getenv",
                    "os.environ.get",
                ):
                    continue
                if default is None and len(call.args) == 2:
                    default = call.args[1]
                name = call.args[0]
                if isinstance(name, ast.Constant) and isinstance(default, ast.Constant):
                    found.setdefault(str(name.value), set()).add(_comparable(default.value))
    return found


# Variables the chart sets from a value of another name.
_CHART_VALUE_OF = {
    "SANDBOX_INACTIVITY_PAUSE_SECONDS": "sandbox.inactivity.pauseSeconds",
    "SANDBOX_INACTIVITY_CLEANUP_SECONDS": "sandbox.inactivity.cleanupSeconds",
}


def check_documented_defaults(
    pages: tuple[str, str] = ("install/configuration.md", "operate/helm-chart.md"),
) -> list[str]:
    """Every default a table states is the code's (configuration) and the chart's (Helm page)."""
    values = yaml.safe_load((ROOT / "deploy/helm/platform/values.yaml").read_text(encoding="utf-8"))

    def in_chart(path: str) -> set[str]:
        value = values
        for key in path.split("."):
            if not isinstance(value, dict) or key not in value:
                return set()
            value = value[key]
        return set() if isinstance(value, (dict, list)) and value else {_comparable(value)}

    code, problems = _defaults_in_code(), []
    for page, column in zip(pages, (2, 1), strict=True):
        for cells in _table_rows(page):
            name = re.fullmatch(r"`([^`]+)`", cells[0])
            stated = re.match(r"`([^`]*)`", cells[column]) if len(cells) > column else None
            if name is None or stated is None:
                continue
            variable = name[1] if name[1].isupper() else None
            if column == 1:
                real = in_chart(f"backend.env.{variable}" if variable else name[1])
            else:
                real = code.get(name[1], set()) - {""}
                if variable in _CHART_VALUE_OF:
                    real = real | in_chart(_CHART_VALUE_OF[variable])
            wrong = real - {_comparable(stated[1])}
            if wrong:
                problems.append(f"{page}: {name[1]} is said to be `{stated[1]}`, it is {wrong}")
    return problems


# Variables the code reads that are not deployment configuration: the egress proxy's and the
# network gate's own container environment, the shell's, a platform convention, or switches of the test suite.
NOT_DEPLOYMENT_CONFIGURATION = frozenset(
    {
        "PATH",
        "PORT",
        "NODE_ENV",
        "EGRESS_ALLOW",
        "EGRESS_BLOCKED",
        "EGRESS_OPENED",
        "EGRESS_PINNED",
        "GATE_CONFIG",
        "MAJORDOME_COMPOSE_ENV_FILE",
        "MAJORDOME_IMAGE_VERSION",
        "MAJORDOME_STRICT_SETTINGS",
        "MAJORDOME_VALIDATE_EVENTS",
        "PLAYWRIGHT_TEST",
        "TEST_DATABASE_URL",
        "KUBERNETES_SERVICE_HOST",
    }
)
_WEB_ENVIRONMENT = re.compile(r"process\.env(?:\.|\[[\"'])([A-Z][A-Z0-9_]+)")
_ENV_READERS = {"getenv", "env_value"}


def _environment_names(source: Path) -> set[str]:
    """Names a source file reads with ``os.getenv``, ``os.environ`` or ``env_value``."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            func = node.func
            reader = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            is_environ_get = (
                reader == "get"
                and isinstance(func, ast.Attribute)
                and ast.unparse(func.value) == "os.environ"
            )
            if reader in _ENV_READERS or is_environ_get:
                names |= {
                    arg.value
                    for arg in node.args
                    if isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and re.fullmatch(r"[A-Z][A-Z0-9_]+", arg.value)
                }
        elif (
            isinstance(node, ast.Subscript)
            and ast.unparse(node.value) == "os.environ"
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            names.add(node.slice.value)
    return names


def check_environment_variables() -> list[str]:
    """Every environment variable the code reads is in install/configuration.md."""
    documented = (DOC / "install" / "configuration.md").read_text(encoding="utf-8")
    read: dict[str, Path] = {}
    for root in ("apps/api/src", "packages"):
        for source in sorted((ROOT / root).rglob("*.py")):
            if "tests" in source.parts:
                continue
            for name in _environment_names(source):
                read.setdefault(name, source)
    # The web application's (its end-to-end suite has switches of its own).
    for source in sorted((ROOT / "apps/web/src").rglob("*.ts*")):
        for name in _WEB_ENVIRONMENT.findall(source.read_text(encoding="utf-8")):
            read.setdefault(name, source)
    return [
        f"install/configuration.md does not document {name} (read in {source.relative_to(ROOT)})"
        for name, source in sorted(read.items())
        if name not in NOT_DEPLOYMENT_CONFIGURATION and f"`{name}`" not in documented
    ]


def check_sign_in_callbacks() -> list[str]:
    """The callback addresses people register at their provider are ones the API answers."""
    router = (ROOT / "apps/api/src/api/routers/auth.py").read_text(encoding="utf-8")
    prefix = re.search(r'APIRouter\(prefix="([^"]+)"', router)
    route = re.search(r'@router\.get\("(/\{provider\}[^"]*callback[^"]*)"\)', router)
    if prefix is None or route is None:
        return ["the sign-in callback route was not found in routers/auth.py"]
    names = r"(google|github|oidc|\{provider\})"
    answered = re.compile(prefix[1] + route[1].replace("{provider}", names))
    return [
        f"{page.relative_to(DOC)}: no such sign-in callback: {address}"
        for page in sorted(DOC.rglob("*.md"))
        for address in re.findall(
            r"/api/auth/[\w{}/-]*callback[\w{}/-]*", page.read_text(encoding="utf-8")
        )
        if not answered.fullmatch(address)
    ]


def check_front_matter() -> list[str]:
    problems = []
    for page in sorted(DOC.rglob("*.md")):
        text = page.read_text(encoding="utf-8")
        if not text.startswith("---\n"):
            continue
        header = text[4:].split("\n---", 1)[0]
        try:
            yaml.safe_load(header)
        except yaml.YAMLError as err:
            line = str(err).splitlines()[0]
            problems.append(f"{page.relative_to(DOC)}: front matter is not valid YAML ({line})")
    return problems


# The documents written for contributors; the changelog names files as they were.
CONTRIBUTOR_DOCUMENTS = (
    "AGENTS.md",
    "CONTRIBUTING.md",
    "README.md",
    "dev/*.md",
    "apps/*/README.md",
    "packages/*/README.md",
    "deploy/**/README.md",
)
# A file of this repository, written from its root, from the document's folder or from the web app.
_REPOSITORY_PATH = re.compile(
    r"(?<![\w/.~-])((?:apps|packages|tests|scripts|deploy|doc|dev|specifications|migrations|src|e2e)/"
    r"[\w.\[\]/-]*[\w\]]\.(?:py|tsx?|mjs|md|ya?ml|sh|json|sql))(?![\w-])"
)


def check_named_files(root: Path = ROOT) -> list[str]:
    problems = []
    for pattern in CONTRIBUTOR_DOCUMENTS:
        for document in sorted(root.glob(pattern)):
            bases = (root, document.parent, root / "apps/web")
            for name in sorted(set(_REPOSITORY_PATH.findall(document.read_text(encoding="utf-8")))):
                if not any((base / name).exists() for base in bases):
                    problems.append(f"{document.relative_to(root)}: no such file: {name}")
    return problems


def main() -> int:
    problems = [
        *check_navigation(),
        *check_no_links_into_dev(),
        *check_retired_phrases(),
        *check_defaults(),
        *check_documented_defaults(),
        *check_environment_variables(),
        *check_sign_in_callbacks(),
        *check_front_matter(),
        *check_named_files(),
    ]
    for problem in problems:
        print(f"docs: {problem}")
    if not problems:
        print("docs: ok")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
