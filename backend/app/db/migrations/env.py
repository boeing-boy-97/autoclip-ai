"""Alembic environment.

The URL is resolved from application settings so there is one source of truth for configuration,
and migrations can never point at a different database than the app.
"""

from __future__ import annotations

import logging
import os
import re
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.core.config import get_settings
from app.db.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _url() -> str:
    """Resolve the database to migrate, and say which one it is.

    Precedence bug this exists to prevent: `pydantic-settings` reads `.env` files after the
    process environment in some configurations, and a checked-out `.env` that sets
    `DATABASE_URL_MIGRATIONS` silently outranked an explicit `DATABASE_URL=...temporary_db` on
    the command line. `alembic upgrade head` then migrated the *live* database while the caller
    believed it was preparing a throwaway one — and exited 0, so nothing complained. The URL is
    logged before connecting, so the operator can see which database is about to change, and an
    explicit `DATABASE_URL` in the environment always wins over the file.
    """
    explicit = os.environ.get("DATABASE_URL")
    settings = get_settings()
    # An explicit DATABASE_URL on the command line is the caller's intent and always wins;
    # otherwise the migration-specific URL (if configured) is preferred over the app's pool URL.
    url = explicit or settings.database_url_migrations or settings.database_url
    logging.getLogger("alembic.env").info("migrating %s", _redact(url))
    return url


def _redact(url: str) -> str:
    """Never log a password."""
    return re.sub(r"://([^:/@]+):([^@]*)@", r"://\1:***@", url)


def run_migrations_offline() -> None:
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _url()
    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
