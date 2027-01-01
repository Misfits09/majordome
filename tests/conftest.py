"""Shared pytest configuration for the Majordome test suite.

The FastAPI ``app`` is a module-level singleton, so tests that swap
``app.state.*`` (scripted orchestrators, fake sandbox drivers, custom stores)
would otherwise leak that state into the next test. This module restores the
original state after every test, which keeps ordering-independent results for
both the unit and integration suites.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from api.main import app

from tests.route_coverage import RouteHits
from tests.support.database_cleanup import Cleaner, database_of

# Tests impersonate tenants through request headers (`X-Tenant-Org-Id`/
# `X-Tenant-User-Id`), which the PostgreSQL store normally rejects for unknown
# identities (foreign key). Development/E2E/CI enable on-demand tenant provisioning;
# enabling it here keeps local runs identical to CI.
os.environ.setdefault("MAJORDOME_AUTO_PROVISION_TENANTS", "true")
# A scripted provider that fails stays failed: no test waits out its "outage" for real.
os.environ.setdefault("MAJORDOME_PROVIDER_WAIT_SECONDS", "0")
# The suite impersonates tenants with headers and relies on the anonymous development
# identity; production mode (see tests/security) turns both off explicitly.
os.environ.setdefault("DEV_AUTH_BYPASS", "true")
os.environ.setdefault("MAJORDOME_TRUST_PROXY_HEADERS", "true")
os.environ.setdefault("MAJORDOME_IDENTITY_PROXIES", "*")  # the test client has no address
# Tests build the schema with create_all; real deployments only ever run Alembic.
os.environ.setdefault("MAJORDOME_AUTO_CREATE_SCHEMA", "true")
# Every event published on the bus is validated against its payload contract.
os.environ.setdefault("MAJORDOME_VALIDATE_EVENTS", "1")
# The application defaults to the Docker driver; unit and integration tests run on the fake
# driver so they need no daemon. Tests of the Docker driver build it explicitly.
os.environ.setdefault("DEFAULT_SANDBOX_DRIVER", "fake")
# Tests never reach the provider's public model listing: context windows come from fixtures.
os.environ.setdefault("MAJORDOME_PROVIDER_CATALOGUE", "0")
# Reading a setting the registry does not declare fails the test instead of silently using the
# code's fallback (api.services.settings.DeclaredSettings).
os.environ.setdefault("MAJORDOME_STRICT_SETTINGS", "1")
# A child measured for coverage starts later, and the sandbox tests start very many Python
# children that run none of our files: only the harness runner's tests measure theirs.
_CHILD_COVERAGE = os.environ.pop("COVERAGE_PROCESS_CONFIG", None)


@pytest.fixture(autouse=True)
def _measure_runner_children(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if _CHILD_COVERAGE and "harness" in request.node.nodeid:
        monkeypatch.setenv("COVERAGE_PROCESS_CONFIG", _CHILD_COVERAGE)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="I/N",
        help="Run only the I-th of N shards (1-based). Whole files are kept together.",
    )
    parser.addoption(
        "--route-hits",
        default=None,
        metavar="FILE",
        help="Write which route handlers were served, for scripts/ci/check_route_coverage.py.",
    )


_ROUTE_HITS = pytest.StashKey[RouteHits]()
_CLEANER = pytest.StashKey[Cleaner]()


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("--route-hits"):
        config.stash[_ROUTE_HITS] = RouteHits(app)
        config.stash[_ROUTE_HITS].start()


def pytest_unconfigure(config: pytest.Config) -> None:
    if _CLEANER in config.stash:
        config.stash[_CLEANER].close()
    if _ROUTE_HITS in config.stash:
        config.stash[_ROUTE_HITS].stop(Path(config.getoption("--route-hits")))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Split the run across CI runners without a plugin: files are dealt out round-robin."""
    spec = config.getoption("--shard")
    if not spec:
        return
    index, total = (int(part) for part in str(spec).split("/"))
    files = sorted({str(item.path) for item in items})
    owner = {path: position % total for position, path in enumerate(files)}
    kept = [item for item in items if owner[str(item.path)] == index - 1]
    deselected = [item for item in items if owner[str(item.path)] != index - 1]
    config.hook.pytest_deselected(items=deselected)
    items[:] = kept


DISPOSABLE_DB_ENV = "MAJORDOME_TEST_DB_IS_DISPOSABLE"


def pytest_sessionstart(session: pytest.Session) -> None:
    """Refuse to run against a database nobody declared disposable, then empty that database.

    The suite deletes rows of the configured database and creates scratch tables in it.
    Pointing it at a developer's working database (the compose Postgres on :5432 looks
    identical) silently destroys data, so a human or the CI service container must opt in
    explicitly.
    """
    configured = os.getenv("DATABASE_URL") or os.getenv("TEST_DATABASE_URL")
    if configured and not (os.getenv("CI") or os.getenv(DISPOSABLE_DB_ENV)):
        pytest.exit(
            f"Refusing to run database tests: set {DISPOSABLE_DB_ENV}=1 to confirm that "
            f"{configured.split('@')[-1]} is a disposable database. They empty every table "
            "and create tables there.",
            returncode=4,
        )
    if configured and not session.config.option.collectonly:
        # The tables are emptied as the schema owner, whose URL has a default of its own: it
        # must not reach another database than the one declared disposable.
        named = (os.getenv("DATABASE_URL"), os.getenv("TEST_DATABASE_URL"), _admin_url())
        if len({database_of(url) for url in named if url}) > 1:
            pytest.exit(
                "Refusing to run database tests: DATABASE_URL, TEST_DATABASE_URL and "
                "ADMIN_DATABASE_URL (localhost:5432/majordome when unset) must name the same "
                "database, because every table of it is emptied.",
                returncode=4,
            )
        cleaner = session.config.stash[_CLEANER] = Cleaner(_admin_url())
        # ``CI`` alone is a variable many tools set, and ``.env`` may name the working database:
        # only the explicit declaration empties every table.
        if os.getenv(DISPOSABLE_DB_ENV):
            cleaner.empty_everything()


def _admin_url() -> str:
    return os.getenv(
        "ADMIN_DATABASE_URL",
        "postgresql+asyncpg://postgres:postgres@localhost:5432/majordome",
    )


# Attributes that tests legitimately replace on the shared application instance.
MUTABLE_APP_STATE_ATTRS = (
    "db_manager",
    "session_store",
    "orchestrator",
    "tool_registry",
    "sandbox_driver",
    "event_bus",
    "llm_gateway",
    "git_engine",
    "slack_assistant",
    # Wave-3 operational bootstrap: a test that flips draining or swaps the backpressure
    # objects must not leak that into the WebSocket/turn tests that follow.
    "draining",
    "attachment_service",
    "transcript_store",
    "mcp_member_tokens",
    "global_concurrency_gate",
    "session_write_locks",
    # External sources read through it; tests install an in-memory repository.
    "source_access",
    # The connect snapshot reads it: one left by an earlier lifespan reads a closed database.
    "goal_store",
)

# Organisations and users the HTTP-level tests impersonate via tenant headers.
#
# The PostgreSQL store enforces `sessions.user_id -> users.id` and
# `sessions.org_id -> organizations.id`. Locally the suite used to run against the
# in-memory store and never noticed the missing rows; with a database configured these
# identities must exist, so they are provisioned idempotently before the first test.
TEST_ORGS: tuple[str, ...] = ("default_org", "test_org", "usage_org")
TEST_USERS: tuple[str, ...] = (
    "dev_user",
    "dev_bob",
    "dev_charlie",
    "dev_david",
    "dev_eve",
    "test_user",
    "admin_user",
    "regular_user",
    "usage_user",
    "user_reset",
    "user_1",
    "user_2",
    "user_3",
    "member_user",
)

_seeded_database_urls: set[str] = set()


@pytest.fixture(autouse=True)
def clean_tenant_state(pytestconfig: pytest.Config) -> None:
    """Delete the test tenants' rows before each test when a database is configured.

    With PostgreSQL the store is shared across the whole session, so a test that changes
    an org-level setting (or leaves a session behind) would leak into the next one. The
    in-memory store hid this because every TestClient lifespan built a fresh store;
    against a real database the suite must isolate itself explicitly.
    """
    if _CLEANER not in pytestconfig.stash:
        return

    # The rows are about to be deleted, so the middleware's "already provisioned" memory
    # of (org, user) pairs must be forgotten with them.
    import api.main

    api.main._provisioned_tenant_pairs.clear()
    pytestconfig.stash[_CLEANER].delete_tenants(TEST_ORGS)


@pytest.fixture
def no_unfinished_work(pytestconfig: pytest.Config) -> None:
    """For a test that starts the whole application on a scripted model: what tests left in other
    organizations would be taken up, and use the script's steps."""
    if _CLEANER in pytestconfig.stash and os.getenv(DISPOSABLE_DB_ENV):
        pytestconfig.stash[_CLEANER].delete_unfinished_work()


@pytest.fixture(autouse=True)
async def seed_test_identities() -> None:
    """Provision the tenant identities the HTTP tests impersonate (once per process).

    Complements `MAJORDOME_AUTO_PROVISION_TENANTS` (which covers sessions created through
    the API): some tests write to the store directly, and a few assert on a specific
    organisation. Skips silently when no database is configured; provisioning errors
    are allowed to surface, because a half-provisioned database must not look like a pass.
    """
    from api.db.models import OrganizationModel, UserModel
    from api.db.session import DatabaseSessionManager

    url = os.getenv("DATABASE_URL") or os.getenv("TEST_DATABASE_URL")
    if not url or url in _seeded_database_urls:
        return

    manager = DatabaseSessionManager(_admin_url())
    try:
        await manager.create_tables()
        async with manager.session() as session:
            for org_id in TEST_ORGS:
                if await session.get(OrganizationModel, org_id) is None:
                    session.add(
                        OrganizationModel(id=org_id, name=org_id, slug=org_id.replace("_", "-"))
                    )
                    await session.flush()
            for user_id in TEST_USERS:
                if await session.get(UserModel, user_id) is None:
                    session.add(
                        UserModel(
                            id=user_id,
                            org_id="default_org",
                            email=f"{user_id}@majordome.fly",
                            name=user_id.replace("_", " ").title(),
                        )
                    )
                    await session.flush()
    finally:
        await manager.close()
    _seeded_database_urls.add(url)


@pytest.fixture(autouse=True)
def slack_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches Slack: a call nothing answers fails here instead of on slack.com."""

    async def refuse(_client: object, *, api_url: str, **_: object) -> None:
        raise ConnectionError(f"tests do not call {api_url}")

    monkeypatch.setattr("slack_sdk.web.async_base_client.AsyncBaseClient._request", refuse)


@pytest.fixture(autouse=True)
def isolate_app_state() -> Iterator[None]:
    """Snapshot and restore the application's mutable state around each test."""
    saved = {name: getattr(app.state, name, None) for name in MUTABLE_APP_STATE_ATTRS}
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(app.state, name, value)


@pytest.fixture(autouse=True)
def _no_openrouter_catalogue_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A turn on an OpenRouter model reads the reasoning efforts it takes; tests stay offline."""
    from api.services import openrouter_efforts

    async def offline() -> list[dict[str, object]]:
        return []

    monkeypatch.setattr(openrouter_efforts, "_fetch_catalogue", offline)
    monkeypatch.setattr(openrouter_efforts.openrouter_efforts, "_expires", 0.0)


@pytest.fixture(autouse=True)
def _reset_process_local_settings() -> Iterator[None]:
    """Org/member settings written without a database live in process memory; isolate tests."""
    from api.services.settings import reset_memory_settings

    reset_memory_settings()
    yield
    reset_memory_settings()


@pytest.fixture(autouse=True)
def _accepts_work_again() -> Iterator[None]:
    """An application that stopped in an earlier test leaves the process draining."""
    from api.services import accepted_turns, shutdown

    shutdown.reset_for_tests()
    yield
    shutdown.reset_for_tests()
    accepted_turns.memory_rows.clear()
    accepted_turns.live_accepted.clear()


@pytest.fixture(autouse=True)
def _reset_process_local_personas() -> Iterator[None]:
    """Development-mode personas live in process memory; isolate tests from each other."""
    from api.services import chat_links, mission_delivery, trigger_intake
    from api.services.mission_records import RunStore
    from api.services.personas import reset_memory_personas
    from api.services.subagents import reset_memory_subagents
    from api.services.teams import reset_memory_teams

    def reset() -> None:
        reset_memory_personas()
        reset_memory_subagents()
        reset_memory_teams()
        mission_delivery.reset_memory()
        chat_links.reset_memory()
        trigger_intake.reset_memory()
        RunStore._MEMORY.clear()

    reset()
    yield
    reset()


@pytest.fixture
def require_database() -> Callable[[Exception, str], None]:
    """Return a helper that skips when PostgreSQL is absent — but fails in CI.

    A database-backed suite that *silently skips* in CI is worse than a failing one:
    it reports green while testing nothing. Locally, skipping is convenient.
    """

    def _check(error: Exception, url: str) -> None:
        message = f"PostgreSQL not accessible on {url}: {error}"
        if os.getenv("CI"):
            pytest.fail(message)
        pytest.skip(message)

    return _check


@pytest.fixture
def fake_mcp_servers(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Probe/list MCP servers against an in-process fixture server instead of the network.

    The real handshake runs (initialize + tools/list through the official client); only the
    transport and the DNS-based SSRF check are replaced, so a registered server genuinely
    becomes ``connected`` with the fixture's tools.
    """
    from api.services import mcp_runtime
    from mcp import Client
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("fixture")

    @server.tool()
    def ping(message: str = "pong") -> str:
        """Echo a message."""
        return message

    async def public(_url: str) -> None:
        return None

    monkeypatch.setattr(mcp_runtime, "connect_remote", lambda _target: Client(server))
    monkeypatch.setattr(mcp_runtime, "resolve_public_target", public)
    return server


@pytest.fixture
async def tenant_rows() -> None:
    """Make sure the orgs/users that direct store tests reference exist.

    The per-test cleanup deletes tenant rows, and only API requests auto-provision them;
    tests that call stores directly need the rows their foreign keys point at.
    """
    from api.db.models import OrganizationModel, UserModel
    from api.db.session import DatabaseSessionManager

    admin_url = os.getenv("ADMIN_DATABASE_URL")
    if not admin_url or not (os.getenv("DATABASE_URL") or os.getenv("TEST_DATABASE_URL")):
        return
    admin = DatabaseSessionManager(admin_url)
    try:
        async with admin.session() as session:
            for org_id in TEST_ORGS:
                if await session.get(OrganizationModel, org_id) is None:
                    session.add(
                        OrganizationModel(id=org_id, name=org_id, slug=org_id.replace("_", "-"))
                    )
                    await session.flush()
            for user_id in TEST_USERS:
                if await session.get(UserModel, user_id) is None:
                    owner = "usage_org" if user_id == "usage_user" else "test_org"
                    session.add(
                        UserModel(
                            id=user_id,
                            org_id=owner,
                            email=f"{user_id}@majordome.fly",
                            name=user_id,
                        )
                    )
                    await session.flush()
    finally:
        await admin.close()


@pytest.fixture(autouse=True)
def _linked_github_tokens_are_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never call GitHub to validate a linked token; the check has its own tests."""

    async def _valid(token: str, api_url: str = "https://api.github.com") -> bool:
        return True

    monkeypatch.setattr("api.services.git_credentials.github_token_is_valid", _valid)


@pytest.fixture(autouse=True)
def _events_keep_their_payload_contract() -> Iterator[None]:
    """Fail any test that published an event whose payload breaks ``event_payloads``."""
    from api.events import CONTRACT_VIOLATIONS

    CONTRACT_VIOLATIONS.clear()
    yield
    violations = list(CONTRACT_VIOLATIONS)
    CONTRACT_VIOLATIONS.clear()
    assert not violations, "event payload contract violated:\n" + "\n".join(sorted(set(violations)))
