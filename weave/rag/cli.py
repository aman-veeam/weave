"""Command-line actions for the knowledge database: rag-secret, rag-migrate, rag-status."""
from pathlib import Path

from .database import Database, new_password
from .index_state import IndexStateRepository
from .migrations import Migrator
from .settings import PostgresSettings


def write_secret(path: Path) -> bool:
    """Create the password file if it does not exist. Never overwrites. Returns True when a file was created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8", newline="\n") as f:  # "x": fails if the file already exists
            f.write(new_password())
    except FileExistsError:
        return False
    return True


def secret(settings: PostgresSettings) -> str:
    created = write_secret(settings.password_file)
    return (f"Created password file {settings.password_file}" if created
            else f"Password file already exists, left unchanged: {settings.password_file}")


def migrate(settings: PostgresSettings) -> str:
    db = Database(settings)
    try:
        if not db.ping():
            return f"Cannot reach Postgres at {settings.host}:{settings.port} (is `docker compose up -d` running?)"
        applied = Migrator(db).migrate()
        return f"Applied migrations: {applied}" if applied else "Database is up to date."
    finally:
        db.dispose()


def status(settings: PostgresSettings) -> str:
    db = Database(settings)
    try:
        if not db.ping():
            return f"Postgres at {settings.host}:{settings.port}: NOT reachable"
        m = Migrator(db)
        lines = [f"Postgres at {settings.host}:{settings.port}/{settings.database}: reachable, version {db.server_version()}",
                 f"pgvector: {db.extension_version('vector') or 'not installed'}, "
                 f"pg_trgm: {db.extension_version('pg_trgm') or 'not installed'}",
                 f"Migrations applied: {sorted(m.applied())} of {[x.version for x in m.available()]}"]
        if db.extension_version("vector"):
            states = IndexStateRepository(db).all()
            lines.append(f"Indexed repos: {len(states)}")
            lines += [f"  {s.repo}@{s.branch}: {s.indexed_sha[:12]} ({s.model_id})" for s in states]
        return "\n".join(lines)
    finally:
        db.dispose()
