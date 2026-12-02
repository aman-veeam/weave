"""Versioned SQL migrations. Files are named NNN_description.sql and applied in number order, once each.

Each file runs in its own transaction together with its bookkeeping row, so a failing file leaves nothing behind.
A file that was already applied must never change: its SHA-256 is stored and checked on every run.
"""
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import text

from .database import Database

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
FILE_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
BOOKKEEPING = """
CREATE SCHEMA IF NOT EXISTS knowledge;
CREATE TABLE IF NOT EXISTS knowledge.schema_migrations (
    version    int PRIMARY KEY,
    name       text NOT NULL,
    sha256     text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);"""


class MigrationError(Exception):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


class Migrator:
    def __init__(self, db: Database, directory: Path = MIGRATIONS_DIR):
        self._db = db
        self._directory = Path(directory)

    @property
    def directory(self) -> Path:
        return self._directory

    def available(self) -> list[Migration]:
        found = []
        for f in self._directory.iterdir():
            if f.suffix != ".sql":
                continue
            m = FILE_NAME.match(f.name)
            if not m:
                raise MigrationError(f"bad migration file name {f.name!r} (expected NNN_description.sql)")
            found.append(Migration(int(m.group(1)), f.name, f.read_text(encoding="utf-8")))
        found.sort(key=lambda x: x.version)
        versions = [x.version for x in found]
        if len(versions) != len(set(versions)):
            raise MigrationError(f"duplicate migration numbers in {self._directory}")
        return found

    def applied(self) -> dict[int, str]:
        """version -> sha256 of every migration recorded in the database."""
        with self._db.engine.begin() as c:
            c.execute(text(BOOKKEEPING))
            return {r.version: r.sha256 for r in c.execute(text("SELECT version, sha256 FROM knowledge.schema_migrations"))}

    def migrate(self) -> list[int]:
        """Apply every pending migration. Returns the versions applied by this call (empty when up to date)."""
        done = self.applied()
        todo = []
        for m in self.available():
            if m.version in done:
                if done[m.version] != m.sha256:
                    raise MigrationError(f"migration {m.name} changed after it was applied; add a new migration instead")
            else:
                todo.append(m)
        for m in todo:
            with self._db.engine.begin() as c:  # one transaction: the SQL and its bookkeeping row commit together
                c.exec_driver_sql(m.sql)
                c.execute(text("INSERT INTO knowledge.schema_migrations(version, name, sha256) VALUES (:v, :n, :s)"),
                          {"v": m.version, "n": m.name, "s": m.sha256})
        return [m.version for m in todo]
