"""Open the session store: PostgreSQL when configured, in-memory otherwise."""

import contextlib
import logging
import os
from dataclasses import dataclass

from sqlalchemy.dialects.postgresql import insert

from api.auth.identity import dev_identity_enabled, is_production
from api.auth.local import bootstrap_initial_admin
from api.bootstrap.runtime import cluster_coordination_enabled
from api.db.maintenance import check_maintenance_access
from api.db.models import OrganizationModel, UserModel
from api.db.schema import assert_schema_current
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.services.resealing import reseal_at_start
from api.services.turn_trace import LEASE_TTL_SECONDS, recover_interrupted_turns
from api.store import InMemorySessionStore
from specifications.interfaces.session import SessionStoreProtocol

logger = logging.getLogger(__name__)

DEFAULT_ORG_ID = "default_org"
DEV_USER_ID = "dev_user"


@dataclass(frozen=True)
class Persistence:
    """The session store and, when a database backs it, its connection manager."""

    session_store: SessionStoreProtocol
    db_manager: DatabaseSessionManager | None


async def open_persistence(database_url: str | None) -> Persistence:
    """Connect to the database, or fall back to memory outside production."""
    if not database_url:
        logger.info("DATABASE_URL not set; using InMemorySessionStore.")
        return Persistence(InMemorySessionStore(), None)

    manager = DatabaseSessionManager(database_url)
    try:
        logger.info(
            "Initializing persistent PostgresSessionStore with %s...", database_url.split("@")[-1]
        )
        await _prepare_schema(manager)
        await _seed_default_identity(manager)
        await bootstrap_initial_admin(manager)
        store = PostgresSessionStore(manager)
        logger.info("PostgresSessionStore initialized successfully.")
        await _run_startup_maintenance(database_url)
    except Exception as db_err:
        if is_production():
            # Falling back to memory in production would silently lose every session on
            # restart and split state across replicas: refuse to start instead.
            raise
        logger.warning(
            "Failed connecting to PostgreSQL (%s); falling back to InMemorySessionStore.", db_err
        )
        with contextlib.suppress(Exception):
            await manager.close()
        return Persistence(InMemorySessionStore(), None)
    return Persistence(store, manager)


async def _prepare_schema(manager: DatabaseSessionManager) -> None:
    auto_create = os.getenv("MAJORDOME_AUTO_CREATE_SCHEMA", "").lower() in ("1", "true", "yes")
    if auto_create and not is_production():
        # Development/test convenience only. Real deployments migrate with Alembic.
        await manager.create_tables()
    else:
        await assert_schema_current(manager)


async def _seed_default_identity(manager: DatabaseSessionManager) -> None:
    """Ensure the default organization (and the dev identity, when enabled) exist for foreign keys."""
    # Replicas starting together on an empty database all come here: the first one's rows stand.
    async with manager.session() as session:
        await session.execute(
            insert(OrganizationModel)
            .values(
                id=DEFAULT_ORG_ID,
                name="Default Organization",
                slug=DEFAULT_ORG_ID.replace("_", "-"),
            )
            .on_conflict_do_nothing()
        )
        if dev_identity_enabled():
            await session.execute(
                insert(UserModel)
                .values(
                    id=DEV_USER_ID,
                    org_id=DEFAULT_ORG_ID,
                    email="dev@majordome.fly",
                    name="Developer",
                )
                .on_conflict_do_nothing()
            )


async def _run_startup_maintenance(database_url: str) -> None:
    """What start-up does across organizations, on the schema-owner connection.

    Turns whose process died mid-flight become ``interrupted``: the cockpit can offer a retry
    instead of silently losing them.
    """
    recovery_manager = DatabaseSessionManager.for_maintenance(database_url)
    try:
        async with recovery_manager.session() as session:
            await check_maintenance_access(session, required=is_production())
        await reseal_at_start(recovery_manager)
        # Only turns whose owner stopped heartbeating: another process (a peer, or the pod this
        # one replaces) may still be running them. Uncoordinated, every `running` trace is dead.
        await recover_interrupted_turns(
            recovery_manager,
            stale_after_seconds=LEASE_TTL_SECONDS if cluster_coordination_enabled() else None,
        )
    finally:
        await recovery_manager.close()
