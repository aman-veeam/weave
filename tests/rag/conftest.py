"""Fixtures for knowledge-database tests.

Database tests run against the real Postgres from docker-compose.yml (no mocks). Each test gets its own new,
empty database, dropped afterwards, so tests never see each other's data or the real knowledge database.
If Postgres is not running, these tests FAIL with instructions instead of silently skipping.
"""
import os
import uuid
from pathlib import Path

import pytest

from weave.rag.database import Database, create_database, drop_database
from weave.rag.migrations import Migrator
from weave.rag.settings import PostgresSettings


def real_data_dir() -> Path:
    return Path(r"C:\weave-data") if os.name == "nt" else Path.home() / ".weave"


# Models are 2.4 GB: tests use the real downloaded copies, not the temp WEAVE_HOME.
os.environ.setdefault("WEAVE_MODELS", str(real_data_dir() / "models"))


def real_password_file() -> Path:
    # The root conftest points WEAVE_HOME at a temp folder, so compute the real default the same way config.py does.
    env = os.environ.get("WEAVE_PG_PASSWORD_FILE")
    if env:
        return Path(env)
    base = Path(r"C:\weave-data") if os.name == "nt" else Path.home() / ".weave"
    return base / "secrets" / "pg_password"


@pytest.fixture(scope="session")
def admin_settings() -> PostgresSettings:
    return PostgresSettings(host=os.environ.get("WEAVE_PG_HOST", "127.0.0.1"),
                            port=int(os.environ.get("WEAVE_PG_PORT", "5432")), password_file=real_password_file())


@pytest.fixture(scope="session")
def admin_db(admin_settings):
    db = Database(admin_settings)
    if not admin_settings.password_file.is_file() or not db.ping():
        pytest.fail("Knowledge Postgres is not reachable. Start it: `python -m weave rag-secret`, then "
                    "`docker compose up -d` in the project folder.", pytrace=False)
    yield db
    db.dispose()


@pytest.fixture
def fresh_db(admin_db):
    name = f"weave_t_{uuid.uuid4().hex[:10]}"
    db = create_database(admin_db, name)
    yield db
    db.dispose()
    drop_database(admin_db, name)


@pytest.fixture
def migrated_db(fresh_db):
    Migrator(fresh_db).migrate()
    return fresh_db
