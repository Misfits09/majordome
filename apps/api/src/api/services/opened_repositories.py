"""The repositories a session has open: the only ones its sandbox's git reads with a credential.

``clone_repository`` adds one, and so does the platform for those it attaches itself (a
mission's). The list lives in the session's metadata under a key no client can set; the git
gateway reads it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

from specifications.interfaces.automation import Mission, TriggerEvent
from specifications.interfaces.session import SessionRecord

OPENED_REPOSITORIES_KEY = "git_repositories"
MAX_OPENED_REPOSITORIES = 100


def opened_entries(repositories: Iterable[str], ref: str | None = None) -> list[list[str]]:
    """The metadata value for ``repositories``: each with the ref it was opened at."""
    return [[repository, ref or ""] for repository in repositories if repository]


def run_repositories(mission: Mission, event: TriggerEvent) -> tuple[str, ...]:
    """The repositories a mission's run works in: the event's own first, then the mission's (a
    review reads them too: the rules it checks against may live in another repository). One on a
    forge besides GitHub goes by its address: a bare ``group/app`` means GitHub."""
    own = event.repository_url or event.repository
    if not own:
        return mission.git_repos
    return (own, *(r for r in mission.git_repos if r.lower() != own.lower()))


def remember_opened(repository: str, ref: str | None = None) -> Callable[[SessionRecord], None]:
    """The ``mutate_session`` change that opens ``repository`` for the session."""
    [entry] = opened_entries([repository], ref)

    def mutate(record: SessionRecord) -> None:
        kept = [e for e in record.metadata.get(OPENED_REPOSITORIES_KEY) or [] if e != entry]
        record.metadata = {
            **record.metadata,
            OPENED_REPOSITORIES_KEY: [*kept, entry][-MAX_OPENED_REPOSITORIES:],
        }

    return mutate


def identify(repository: str, web_urls: Mapping[str, str]) -> tuple[str, str] | None:
    """``(forge, path)`` in lower case for a bare ``owner/name`` or a repository URL."""
    text = repository.strip().rstrip("/").removesuffix(".git").lower()
    if "://" not in text:
        return ("github", text)
    for forge, web_url in web_urls.items():
        prefix = f"{web_url.rstrip('/').lower()}/"
        if text.startswith(prefix):
            return (forge, text.removeprefix(prefix))
    return None


def opened_repositories(
    record: SessionRecord, web_urls: Mapping[str, str]
) -> dict[tuple[str, str], set[str]]:
    """Every repository the session has open, with the refs it was opened at."""
    entries = list(record.metadata.get(OPENED_REPOSITORIES_KEY) or [])
    if record.git_repo:
        entries += opened_entries([record.git_repo], record.git_branch)
    opened: dict[tuple[str, str], set[str]] = {}
    for repository, ref in entries:
        if found := identify(repository, web_urls):
            opened.setdefault(found, set()).add(ref)
    return opened
