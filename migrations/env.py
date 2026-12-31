"""Alembic async environment configuration for Majordome database migrations."""

import asyncio
import logging
import os
import sys
from logging.config import fileConfig

from alembic import context
from alembic.runtime.migration import MigrationContext
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# Ensure python path includes apps/api/src and packages
sys.path.insert(0, os.path.abspath("apps/api/src"))

from api.db.compatibility import check_newer_schema, knows, record_oldest_code
from api.db.maintenance import full_access_for_migrations
from api.db.migration_run import giving_way, one_migration_at_a_time
from api.db.models import Base

logger = logging.getLogger("alembic.majordome")
config = context.config

# Embedded runs (tests, development) keep the host application's logging.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

default_db_url = os.getenv(
    "DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5432/majordome",
)
config.set_main_option("sqlalchemy.url", default_db_url)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def _asks_for_this_build() -> bool:
    """Whether this run brings the schema to this build's head, as every start does."""
    try:
        target = context.get_revision_argument()
    except KeyError:  # `alembic current` and the like have no target
        return False
    targets = {target} if isinstance(target, str) else set(target or ())
    return targets == set(context.script.get_heads())


def _moves_the_schema() -> bool:
    """Whether this run applies or reverts a migration, rather than find nothing to do."""
    try:
        target = context.get_revision_argument()
    except KeyError:
        return False
    targets = {target} if isinstance(target, str) else set(target or ())
    return targets != set(context.get_context().get_current_heads())


def _is_ahead_of_this_build(connection: Connection) -> bool:
    """The schema of a newer release that this one can use as it is; raises when it cannot."""
    unknown = [r for r in context.get_context().get_current_heads() if not knows(context.script, r)]
    for revision in unknown:
        check_newer_schema(connection, context.script, revision)
        logger.warning("The schema is at %s, of a newer release: left as it is.", revision)
    return bool(unknown)


def _record_oldest_code(*, ctx: MigrationContext, heads: set[str], **_: object) -> None:
    for revision in heads:
        if ctx.connection is not None:
            record_oldest_code(ctx.connection, context.script, revision)


def _migrate(connection: Connection) -> None:
    # One transaction per migration: together they would hold every lock until the last one ends.
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        transaction_per_migration=True,
        on_version_apply=_record_oldest_code,
    )
    if connection.dialect.name != "postgresql":
        with context.begin_transaction():
            context.run_migrations()
        return
    if _asks_for_this_build() and _is_ahead_of_this_build(connection):
        return
    with full_access_for_migrations(connection, required=_moves_the_schema()):
        with context.begin_transaction():
            context.run_migrations()
        # A database that was at this head before builds wrote it down.
        for revision in context.get_context().get_current_heads():
            record_oldest_code(connection, context.script, revision)
        connection.commit()


def do_run_migrations(connection: Connection) -> None:
    if connection.dialect.name != "postgresql":
        _migrate(connection)
        return
    with one_migration_at_a_time(connection):
        giving_way(connection, lambda: _migrate(connection))


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine and associate a connection with the context."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
