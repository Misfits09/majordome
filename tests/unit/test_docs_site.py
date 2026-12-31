"""The user documentation site stays navigable, user-facing and in step with the code."""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _checks():
    spec = importlib.util.spec_from_file_location("check_docs", ROOT / "scripts" / "check_docs.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_page_is_in_the_navigation_and_every_entry_exists() -> None:
    assert _checks().check_navigation() == []


def test_the_site_never_links_into_the_developer_documentation() -> None:
    assert _checks().check_no_links_into_dev() == []


def test_no_page_describes_retired_features_or_old_paths() -> None:
    assert _checks().check_retired_phrases() == []


def test_every_page_has_front_matter_the_site_can_parse() -> None:
    assert _checks().check_front_matter() == []


def test_the_defaults_the_site_states_match_the_code() -> None:
    assert _checks().check_defaults() == []
    assert _checks().check_documented_defaults() == []


def test_a_wrong_default_or_an_undocumented_web_variable_is_reported(tmp_path: Path) -> None:
    checks = _checks()
    shutil.copytree(ROOT / "doc", tmp_path / "doc")
    checks.DOC = tmp_path / "doc"
    page = checks.DOC / "install" / "configuration.md"
    text = page.read_text()
    row = "| `SANDBOX_INACTIVITY_PAUSE_SECONDS` | int | `1800`"
    page.write_text(text.replace(row, row.replace("1800", "300")).replace("`BACKEND_URL`", ""))
    chart = checks.DOC / "operate" / "helm-chart.md"
    pool = "| `MAJORDOME_DB_COMMAND_TIMEOUT_SECONDS` | `120`"
    assert pool in chart.read_text()
    chart.write_text(chart.read_text().replace(pool, pool.replace("120", "60")))

    defaults = " ".join(checks.check_documented_defaults())
    assert "SANDBOX_INACTIVITY_PAUSE_SECONDS" in defaults
    assert "MAJORDOME_DB_COMMAND_TIMEOUT_SECONDS" in defaults
    (missing,) = checks.check_environment_variables()
    assert "BACKEND_URL" in missing and "apps/web/src" in missing


def test_the_files_contributor_documents_name_exist(tmp_path: Path) -> None:
    assert _checks().check_named_files() == []
    (tmp_path / "packages/p").mkdir(parents=True)
    (tmp_path / "packages/p/README.md").write_text("Run `tests/unit/test_gone.py`.")

    assert _checks().check_named_files(tmp_path) == [
        "packages/p/README.md: no such file: tests/unit/test_gone.py"
    ]


def test_the_developer_documentation_is_outside_the_site() -> None:
    assert (ROOT / "dev" / "architecture.md").exists()
    assert (ROOT / "dev" / "security-and-tenancy.md").exists()
    assert not list((ROOT / "doc").glob("architecture"))


def test_only_lasting_documents_are_kept_in_dev() -> None:
    """Plans, trackers and status notes belong in the issue tracker, not in the repository."""
    kept = sorted(path.name for path in (ROOT / "dev").rglob("*") if path.is_file())
    assert kept == ["architecture.md", "security-and-tenancy.md"]


ALLOWED_MARKDOWN = {
    "AGENTS.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "README.md",
    "SECURITY.md",
    "dev/architecture.md",
    "dev/security-and-tenancy.md",
}


def _tracked_files() -> list[str]:
    import subprocess

    listing = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    return [name for name in listing.splitlines() if (ROOT / name).is_file()]


def test_markdown_outside_the_site_is_limited_to_lasting_documents() -> None:
    """Plans, roadmaps, trackers and status notes are not committed (see AGENTS.md)."""
    stray = [
        name
        for name in _tracked_files()
        if name.endswith(".md")
        and not name.startswith("doc/")
        and not name.endswith("/README.md")
        and name not in ALLOWED_MARKDOWN
    ]
    assert stray == []


def test_no_internal_tracking_references_remain() -> None:
    """Comments and docs must stand on their own, not point at plan items that no longer exist."""
    import re

    pattern = re.compile(r"plan M\d|[Ss]pec §|gap G\d|ship gate|tracker [MS]\d")
    scanned = (".py", ".ts", ".tsx", ".md", ".yaml", ".yml")
    offenders = [
        name
        for name in _tracked_files()
        if name.endswith(scanned)
        and name not in {"CHANGELOG.md", "tests/unit/test_docs_site.py"}
        and pattern.search((ROOT / name).read_text(errors="ignore"))
    ]
    assert offenders == []


def test_the_callback_addresses_to_register_exist(tmp_path: Path, monkeypatch) -> None:
    checks = _checks()
    assert checks.check_sign_in_callbacks() == []

    page = tmp_path / "sso.md"
    page.write_text("Register `https://x.test/api/auth/callback/google`.", encoding="utf-8")
    monkeypatch.setattr(checks, "DOC", tmp_path)
    assert len(checks.check_sign_in_callbacks()) == 1
