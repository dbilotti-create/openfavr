"""Alembic migration environment supporting both SQLite and PostgreSQL."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from openfavr.db import normalize_sqlalchemy_url

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

DEFAULT_INI_URL = "sqlite:///build/openfavr_portal.db"
env_db_url = os.environ.get("DATABASE_URL", "").strip()
configured_url = config.get_main_option("sqlalchemy.url", "")
if env_db_url and (not configured_url or configured_url == DEFAULT_INI_URL):
    config.set_main_option("sqlalchemy.url", normalize_sqlalchemy_url(env_db_url))
elif configured_url:
    config.set_main_option("sqlalchemy.url", normalize_sqlalchemy_url(configured_url))

target_metadata = None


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


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
