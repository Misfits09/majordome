"""Every use of a symbol, with Python's same-named methods told apart by their class.

Lines holding the name are found by search; Python files are then parsed in the sandbox with the
standard library (no language server) to say what each use is on: ``self``, the class's name, a
value built from it or annotated with it. A use it cannot attribute is said to be one.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass

from agent_core.tools.clamp import clamp_output
from agent_core.tools.code_search import Where, find_lines, symbol_words
from specifications.interfaces.sandbox import SandboxDriverProtocol

MAX_PARSED_FILES = 300
_MAX_SHOWN = 200
_EMPTY_BASES = frozenset({"object", "ABC"})  # they bring no method of the project's
_DOTTED = re.compile(r"(?:^|[\s.])([A-Za-z_]\w*)(?:\.|::|#)[A-Za-z_]\w*(?:\(\))?$")

# Prints one JSON object per class and per use of the name. Runs with ``-I``: nothing of the
# repository is imported, its files are only parsed.
_PARSER = r"""
import ast, json, sys
name = sys.argv[1]

def last(node):
    return getattr(node, "id", None) or getattr(node, "attr", None)

def base_name(node):
    return last(node.value if isinstance(node, ast.Subscript) else node) or "?"

def typed(node):
    if isinstance(node, ast.Call):
        made = last(node.func) or ""
        return made if made[:1].isupper() else None
    return None

def annotated(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.split("[")[0].split("|")[0].strip().split(".")[-1]
    if isinstance(node, ast.BinOp):
        return annotated(node.left)
    if isinstance(node, ast.Subscript):
        return annotated(node.slice) if last(node.value) == "Optional" else None
    return last(node)

def bound(node):
    if isinstance(node, ast.Assign):
        return [(t, typed(node.value)) for t in node.targets]
    if isinstance(node, ast.AnnAssign):
        return [(node.target, annotated(node.annotation))]
    return []

def key(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and last(node.value) == "self":
        return "self." + node.attr
    return None

def parse(path):
    tree = ast.parse(open(path, "rb").read())
    def say(kind, line, owner=None):
        print(json.dumps({"f": path, "l": line, "k": kind, "o": owner}))

    def on(value, cls, env):
        if cls and isinstance(value, ast.Name) and value.id in ("self", "cls"):
            return cls.name
        if isinstance(value, ast.Call):
            if last(value.func) == "super":
                return base_name(cls.bases[0]) if cls and cls.bases else None
            return typed(value)
        found = env.get(key(value))
        if found:
            return found
        written = last(value) or ""
        return written if written[:1].isupper() else None

    def walk(node, cls, env):
        functions = (ast.FunctionDef, ast.AsyncFunctionDef)
        if isinstance(node, ast.ClassDef):
            cls, env = node, dict(env)
            defines = any(getattr(item, "name", None) == name for item in node.body)
            bases = [base_name(b) for b in node.bases]
            print(json.dumps({"c": node.name, "b": bases, "d": defines}))
            if node.name == name:
                say("def", node.lineno)
            for item in ast.walk(node):
                for target, kind in bound(item):
                    if kind and (key(target) or "").startswith("self."):
                        env[key(target)] = kind
            for item in node.body:
                if isinstance(item, functions) and item.name == name:
                    say("def", item.lineno, node.name)
                walk(item, cls, env)
            for item in node.decorator_list + node.bases:
                walk(item, None, env)
            return
        if isinstance(node, functions):
            env = dict(env)
            args = node.args
            for arg in args.posonlyargs + args.args + args.kwonlyargs:
                if arg.annotation is not None:
                    env[arg.arg] = annotated(arg.annotation)
            if node.name == name and not (cls and node in cls.body):
                say("def", node.lineno)
        for target, kind in bound(node):
            if key(target):
                env[key(target)] = kind
        if isinstance(node, ast.Attribute) and node.attr == name:
            say("attr", node.end_lineno, on(node.value, cls, env))
        elif isinstance(node, ast.Name) and node.id == name:
            say("name", node.lineno)
        elif isinstance(node, ast.alias) and name in (node.name, node.asname):
            say("name", getattr(node, "lineno", 0))
        for child in ast.iter_child_nodes(node):
            walk(child, cls, env)

    walk(tree, None, {})

for path in sys.argv[2:]:
    try:
        parse(path)
    except Exception:
        pass
"""


@dataclass(frozen=True)
class _Use:
    kind: str  # "def", "attr" or "name"
    owner: str | None


@dataclass
class _Parsed:
    uses: dict[tuple[str, int], list[_Use]]
    classes: dict[str, tuple[list[str], bool]]  # name -> (bases, defines the name)

    def inherits(self, cls: str, base: str, seen: frozenset[str] = frozenset()) -> bool:
        if cls == base:
            return True
        bases = self.classes.get(cls, ([], False))[0]
        return any(self.inherits(b, base, seen | {cls}) for b in bases if b not in seen)

    def resolved(self, cls: str, seen: frozenset[str] = frozenset()) -> bool:
        """Whether every class ``cls`` derives from was read."""
        if cls in _EMPTY_BASES:
            return True
        if cls not in self.classes:
            return False
        return all(b in seen or self.resolved(b, seen | {cls}) for b in self.classes[cls][0])

    def group(self, use: _Use, asked: str) -> str:
        """``mine``, ``other`` or ``unsure``: whose use of the name this is."""
        if use.kind != "attr" and use.owner is None:
            return "other"  # a module-level function or variable of the same name
        if use.owner is None:
            return "unsure"
        if self.inherits(use.owner, asked):
            return "mine"
        # A class ``asked`` derives from may be the same, and so may any class when either one
        # derives from a class that was not read.
        apart = self.resolved(use.owner) and self.resolved(asked)
        return "other" if apart and not self.inherits(asked, use.owner) else "unsure"


def _split(line: str) -> tuple[str, int, str] | None:
    path, number, text = [*line.split(":", 2), "", ""][:3]
    return (path, int(number), text.strip()) if number.isdigit() else None


async def _parse(
    driver: SandboxDriverProtocol, session_id: str, name: str, files: list[str]
) -> _Parsed:
    parsed = _Parsed({}, {})
    if not files:
        return parsed
    quoted = " ".join(shlex.quote(path) for path in files[:MAX_PARSED_FILES])
    command = f"python3 -I -c {shlex.quote(_PARSER)} {shlex.quote(name)} {quoted}"
    result = await driver.exec_command(session_id=session_id, command=command, timeout_seconds=60)
    for line in (result.stdout or "").splitlines():
        try:
            found = json.loads(line)
            if "c" in found:
                bases, defines = parsed.classes.get(found["c"], ([], False))
                parsed.classes[found["c"]] = (bases + found["b"], defines or found["d"])
            else:
                use = _Use(found["k"], found["o"])
                parsed.uses.setdefault((found["f"], found["l"]), []).append(use)
        except (ValueError, KeyError):
            continue
    return parsed


def _sections(
    lines: list[tuple[str, int, str]], parsed: _Parsed, asked: str | None
) -> dict[str, list[str]]:
    titles = {
        "mine": f"Of {asked} (definition and uses):",
        "unsure": "Receiver not told apart, check each:",
        "other": "Same name on something else:",
        "all": "Uses in Python, with the class each is on where it can be told:",
        "text": "Matched by word only (strings, comments, other languages):",
    }
    sections: dict[str, list[str]] = {title: [] for title in titles.values()}
    for path, number, text in lines:
        uses = parsed.uses.get((path, number), [])
        shown = f"{path}:{number}: {text[:_MAX_SHOWN]}"
        if not uses:
            sections[titles["text"]].append(shown)
        elif asked is None:
            owners = ", ".join(dict.fromkeys(use.owner for use in uses if use.owner))
            sections[titles["all"]].append(f"{shown}  [{owners}]" if owners else shown)
        else:
            groups = {parsed.group(use, asked) for use in uses}
            best = next(g for g in ("mine", "unsure", "other") if g in groups)
            sections[titles[best]].append(shown)
    return sections


async def find_references(
    driver: SandboxDriverProtocol,
    session_id: str,
    query: str,
    path: str,
    file_glob: str | None = None,
    max_results: int = 100,
) -> str:
    """Every line that uses ``query`` (``name`` or ``Class.method``) under ``path``."""
    words = symbol_words(query)
    if len(words) != 1:
        return "Error: references=true takes one symbol name, or Class.method."
    name, limit = words[0], max(1, min(max_results, 500))
    dotted = _DOTTED.search(query.strip())
    where = Where(driver, session_id, path, file_glob, limit)
    word = rf"(^|[^A-Za-z0-9_$]){re.escape(name)}([^A-Za-z0-9_$]|$)"
    matched = await find_lines(where, word, limit + 1, ignore_case=False)
    lines = sorted(split for line in matched[:limit] if (split := _split(line)))
    if not lines:
        return f"No use of {name!r} found under {path!r}."
    python = list(dict.fromkeys(file for file, _, _ in lines if file.endswith(".py")))
    parsed = await _parse(driver, session_id, name, python)
    asked = dotted[1] if dotted and dotted[1] in parsed.classes else None
    body = [
        "\n".join([title, *found])
        for title, found in _sections(lines, parsed, asked).items()
        if found
    ]
    if len(matched) > limit:
        body.append(
            f"[stopped at {limit:,} matching lines, there are more: narrow path or file_glob]"
        )
    return clamp_output("\n\n".join(body))
