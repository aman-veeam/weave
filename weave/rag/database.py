"""Connections to the knowledge database. One Database object per settings; engines are created on first use."""
import secrets

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .settings import PostgresSettings, check_identifier


class Database:
    def __init__(self, settings: PostgresSettings):
        self._settings = settings
        self._engine: Engine | None = None
        self._async_engine: AsyncEngine | None = None

    @property
    def settings(self) -> PostgresSettings:
        return self._settings

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            self._engine = create_engine(self._settings.sync_url, pool_pre_ping=True,
                                         connect_args={"connect_timeout": self._settings.connect_timeout_s})
        return self._engine

    @property
    def async_engine(self) -> AsyncEngine:
        if self._async_engine is None:
            self._async_engine = create_async_engine(self._settings.async_url, pool_pre_ping=True,
                                                     connect_args={"timeout": self._settings.connect_timeout_s})
        return self._async_engine

    def ping(self) -> bool:
        try:
            with self.engine.connect() as c:
                return c.execute(text("SELECT 1")).scalar() == 1
        except OperationalError:
            return False

    def server_version(self) -> str:
        with self.engine.connect() as c:
            return c.execute(text("SHOW server_version")).scalar()

    def extension_version(self, name: str) -> str | None:
        """Installed version of an extension in this database, or None if it is not installed."""
        with self.engine.connect() as c:
            return c.execute(text("SELECT extversion FROM pg_extension WHERE extname = :n"), {"n": name}).scalar()

    def dispose(self):
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
        # The async engine holds no open connections unless async code used it; dropping the reference is enough.
        self._async_engine = None


def create_database(admin: Database, name: str) -> Database:
    """Create an empty database on the same server (tests use this for isolation). Returns a Database for it."""
    check_identifier(name, "database")
    with admin.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.execute(text(f"CREATE DATABASE {name}"))
    return Database(admin.settings.with_database(name))


def drop_database(admin: Database, name: str):
    check_identifier(name, "database")
    if name == admin.settings.database:
        raise ValueError("refusing to drop the database the admin connection uses")
    with admin.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :n AND pid <> "
                       "pg_backend_pid()"), {"n": name})
        c.execute(text(f"DROP DATABASE IF EXISTS {name}"))


def new_password() -> str:
    """43 URL-safe characters (256 bits of randomness)."""
    return secrets.token_urlsafe(32)
