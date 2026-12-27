"""Which repositories of a workspace depend on which, read from their manifests' own fields.

A repository depends on another when a dependency it declares is a package the other publishes,
a path into the other's folder, or a git URL ending in its name. The folder's name alone says
nothing: a repository called ``api`` is not what an unrelated ``fastapi`` dependency means.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

MANIFESTS = ("package.json", "pyproject.toml", "requirements.txt", "go.mod", "Cargo.toml")
_MARK = "__MAJORDOME_MANIFEST__:"
_MAX_BYTES = 200_000
_REQUIREMENT = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?:@\s*(\S+))?")
_GO_REQUIRE = re.compile(r"^\s*(?:require\s+)?([\w.~-]+\.[\w.~-]+/\S+)\s+v\S+", re.MULTILINE)


@dataclass
class Manifests:
    """What one repository publishes and what it asks for."""

    names: set[tuple[str, str]] = field(default_factory=set)  # (ecosystem, package)
    wants: set[tuple[str, str]] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)  # relative to the repository
    urls: set[str] = field(default_factory=set)

    def reference(self, value: object) -> bool:
        """Record ``value`` if it points somewhere (a path or a URL) rather than a version."""
        text = str(value)
        if "://" in text or text.startswith(("git@", "git+")):
            self.urls.add(text)
        elif text.startswith(("file:", "link:", "./", "../")):
            self.paths.add(text.removeprefix("file:").removeprefix("link:"))
        else:
            return False
        return True


def manifests_command() -> str:
    return (
        f"for f in {' '.join(shlex.quote(name) for name in MANIFESTS)}; do "
        f'if [ -f "$f" ]; then echo "{_MARK}$f"; head -c {_MAX_BYTES} "$f"; echo; fi; done'
    )


def _sections(output: str) -> dict[str, str]:
    found: dict[str, list[str]] = {}
    name = ""
    for line in output.splitlines():
        if line.startswith(_MARK):
            name = line.removeprefix(_MARK)
            found[name] = []
        elif name:
            found[name].append(line)
    return {key: "\n".join(lines) for key, lines in found.items()}


def _table(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _python_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _npm(text: str, found: Manifests) -> None:
    data = _table(json.loads(text))
    if name := data.get("name"):
        found.names.add(("npm", str(name)))
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        for package, version in _table(data.get(section)).items():
            if not found.reference(version):
                found.wants.add(("npm", package))


def _python_requirements(lines: Iterable[object], found: Manifests) -> None:
    for line in lines:
        text = str(line).split(" #")[0].strip()
        target = re.sub(r"^(?:-e|--editable)[\s=]+", "", text)
        if found.reference(target):
            continue
        if match := _REQUIREMENT.match(text):
            found.wants.add(("python", _python_name(match[1])))
            if match[2]:
                found.reference(match[2])


def _python(text: str, found: Manifests) -> None:
    data = tomllib.loads(text)
    project, tool = _table(data.get("project")), _table(data.get("tool"))
    poetry = _table(tool.get("poetry"))
    for name in (project.get("name"), poetry.get("name")):
        if name:
            found.names.add(("python", _python_name(str(name))))
    groups = [project.get("dependencies")]
    groups += list(_table(project.get("optional-dependencies")).values())
    groups += list(_table(data.get("dependency-groups")).values())
    for group in groups:
        _python_requirements([item for item in group or [] if isinstance(item, str)], found)
    _keyed("python", _table(poetry.get("dependencies")), found)
    for source in _table(_table(tool.get("uv")).get("sources")).values():
        _located(_table(source), found)


def _located(spec: Mapping[str, Any], found: Manifests) -> None:
    if path := spec.get("path"):
        found.paths.add(str(path))
    if url := spec.get("git"):
        found.urls.add(str(url))


def _keyed(ecosystem: str, table: Mapping[str, Any], found: Manifests) -> None:
    """A table of dependencies by name (poetry, cargo), each with a version or where it is."""
    for key, spec in table.items():
        _located(_table(spec), found)
        if not _table(spec).get("path") and not _table(spec).get("git"):
            name = str(_table(spec).get("package") or key)
            found.wants.add((ecosystem, _python_name(name) if ecosystem == "python" else name))


def _cargo(text: str, found: Manifests) -> None:
    data = tomllib.loads(text)
    if name := _table(data.get("package")).get("name"):
        found.names.add(("cargo", str(name)))
    for holder in (data, _table(data.get("workspace"))):
        for section in ("dependencies", "dev-dependencies", "build-dependencies"):
            _keyed("cargo", _table(holder.get(section)), found)


def _go(text: str, found: Manifests) -> None:
    if module := re.search(r"^module\s+(\S+)", text, re.MULTILINE):
        found.names.add(("go", module[1]))
    found.wants.update(("go", required) for required in _GO_REQUIRE.findall(text))
    found.paths.update(re.findall(r"=>\s+(\.\.?/\S+)", text))


def _requirements(text: str, found: Manifests) -> None:
    _python_requirements([line for line in text.splitlines() if line.strip()[:1] != "#"], found)


_READERS = {
    "package.json": _npm,
    "pyproject.toml": _python,
    "requirements.txt": _requirements,
    "go.mod": _go,
    "Cargo.toml": _cargo,
}


def parse_manifests(output: str) -> Manifests:
    """Read what :func:`manifests_command` printed; a manifest that does not parse says nothing."""
    found = Manifests()
    for name, text in _sections(output).items():
        try:
            _READERS[name](text, found)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return found


def _asks_for(wanted: tuple[str, str], published: tuple[str, str]) -> bool:
    # A Go module is also required by the packages and nested modules under its path.
    return wanted == published or (
        wanted[0] == published[0] == "go" and wanted[1].startswith(published[1] + "/")
    )


def _points_into(repo_dir: str, manifests: Manifests, other: str) -> bool:
    for path in manifests.paths:
        target = posixpath.normpath(posixpath.join(repo_dir, path))
        if target == other or target.startswith(other + "/"):
            return True
    name = posixpath.basename(other)
    return any(
        re.split(r"[/:]", url.split("#")[0].split("?")[0].rstrip("/"))[-1]
        .split("@")[0]
        .removesuffix(".git")
        == name
        for url in manifests.urls
    )


def dependencies_between(repositories: Mapping[str, Manifests]) -> dict[str, list[str]]:
    """For each repository folder, the names of the other folders it depends on."""
    result: dict[str, list[str]] = {}
    for repo_dir, manifests in repositories.items():
        result[repo_dir] = sorted(
            posixpath.basename(other)
            for other, published in repositories.items()
            if other != repo_dir
            and (
                any(_asks_for(w, n) for w in manifests.wants for n in published.names)
                or _points_into(repo_dir, manifests, other)
            )
        )
    return result
