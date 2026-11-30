import os
import sys
import time

from alembic import context
from sqlalchemy import engine_from_config, pool, text
from sqlalchemy.exc import OperationalError

from costguard.db import Base

config = context.config
config.set_main_option("sqlalchemy.url", os.environ.get("DATABASE_URL", config.get_main_option("sqlalchemy.url")))
target_metadata = Base.metadata


def run_migrations_offline():
    context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


# Arbitrary constant identifying CostGuard's migration lock among Postgres advisory locks.
MIGRATION_LOCK_ID = 7_301_240_771


def _connect_with_retry(engine, wait_seconds: float):
    """The database may still be starting (a Kubernetes init container races Postgres)."""
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return engine.connect()
        except OperationalError:
            if time.monotonic() >= deadline:
                raise
            print("waiting for the database...", file=sys.stderr, flush=True)
            time.sleep(2)


def run_migrations_online():
    engine = engine_from_config(config.get_section(config.config_ini_section, {}),
                                prefix="sqlalchemy.", poolclass=pool.NullPool)
    wait = float(os.environ.get("COSTGUARD_MIGRATION_DB_WAIT_SECONDS", "120"))
    with _connect_with_retry(engine, wait) as connection:
        postgres = connection.dialect.name == "postgresql"
        if postgres:
            # Replicas starting together migrate one at a time; the others then find nothing to do.
            connection.execute(text("SELECT pg_advisory_lock(:id)"), {"id": MIGRATION_LOCK_ID})
            connection.commit()
        try:
            context.configure(connection=connection, target_metadata=target_metadata)
            with context.begin_transaction():
                context.run_migrations()
        finally:
            if postgres:
                connection.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": MIGRATION_LOCK_ID})
                connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
