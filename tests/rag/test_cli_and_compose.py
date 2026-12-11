"""CLI actions (rag-secret / rag-migrate / rag-status) and the docker-compose.yml safety properties."""
import os
import subprocess
import sys
from pathlib import Path

import yaml

from weave.rag import cli
from weave.rag.migrations import Migrator
from weave.rag.settings import PostgresSettings

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"
VERSIONS = [m.version for m in Migrator(None).available()]  # every migration file in the repo


# ---- rag-secret ------------------------------------------------------------------------------------------------

def test_write_secret_creates_once_and_never_overwrites(tmp_path):
    f = tmp_path / "secrets" / "pg_password"
    assert cli.write_secret(f) is True
    first = f.read_text(encoding="utf-8")
    assert len(first) == 43
    assert cli.write_secret(f) is False
    assert f.read_text(encoding="utf-8") == first


def test_secret_messages(tmp_path):
    s = PostgresSettings(password_file=tmp_path / "pw")
    assert cli.secret(s).startswith("Created password file")
    assert cli.secret(s).startswith("Password file already exists")


# ---- rag-migrate / rag-status ----------------------------------------------------------------------------------

def test_migrate_and_status_when_postgres_is_unreachable(admin_settings):
    s = PostgresSettings(port=1, password_file=admin_settings.password_file, connect_timeout_s=2)
    assert "Cannot reach Postgres" in cli.migrate(s)
    assert "NOT reachable" in cli.status(s)


def test_status_before_and_after_migrate(fresh_db):
    s = fresh_db.settings
    before = cli.status(s)
    assert "reachable, version 16." in before and "pgvector: not installed" in before and f"Migrations applied: [] of {VERSIONS}" in before
    assert cli.migrate(s) == f"Applied migrations: {VERSIONS}"
    assert cli.migrate(s) == "Database is up to date."
    after = cli.status(s)
    assert "pgvector: 0.8.1, pg_trgm: 1.6" in after and f"Migrations applied: {VERSIONS} of {VERSIONS}" in after and "Indexed repos: 0" in after


def test_status_lists_indexed_repos(migrated_db):
    from weave.rag.index_state import IndexState, IndexStateRepository
    IndexStateRepository(migrated_db).set(IndexState("k8s-restore", "main", "ab" * 20, "qwen3-emb-0.6b@1024"))
    assert "  k8s-restore@main: abababababab (qwen3-emb-0.6b@1024)" in cli.status(migrated_db.settings)


def test_backfill_identifiers_fills_old_rows_and_status_reports_them(migrated_db):
    from llama_index.core.schema import TextNode

    from weave.rag.settings import VectorTableSettings
    from weave.rag.vector_table import VectorTable
    table = VectorTable(migrated_db, VectorTableSettings())
    table.setup()
    table.store.add([TextNode(id_="00000000-0000-0000-0000-000000000001", text="def restorePvc(): pass",
                              embedding=[0.1] * 1024, metadata={"repo": "r", "branch": "main", "path": "a.py"})])
    assert "Chunks without identifier keywords: 1 (run `python -m weave rag-backfill-identifiers`)" in cli.status(migrated_db.settings)
    assert cli.backfill_identifiers(migrated_db.settings) == "Filled identifier keywords for 1 chunks."
    assert "without identifier" not in cli.status(migrated_db.settings)
    assert cli.backfill_identifiers(migrated_db.settings) == "Filled identifier keywords for 0 chunks."


def test_command_line_entry_point(fresh_db):
    env = {**os.environ, "WEAVE_PG_DATABASE": fresh_db.settings.database,
           "WEAVE_PG_PASSWORD_FILE": str(fresh_db.settings.password_file),
           "WEAVE_PG_HOST": fresh_db.settings.host, "WEAVE_PG_PORT": str(fresh_db.settings.port)}

    def run(cmd):
        r = subprocess.run([sys.executable, "-m", "weave", cmd], cwd=ROOT, env=env, capture_output=True, text=True,
                           timeout=120)
        assert r.returncode == 0, r.stderr
        return r.stdout

    assert f"Applied migrations: {VERSIONS}" in run("rag-migrate")
    assert f"Migrations applied: {VERSIONS} of {VERSIONS}" in run("rag-status")
    assert "Filled identifier keywords for 0 chunks." in run("rag-backfill-identifiers")


# ---- docker-compose.yml ----------------------------------------------------------------------------------------

def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def test_compose_pins_the_exact_image():
    assert compose()["services"]["postgres"]["image"] == "pgvector/pgvector:0.8.1-pg16"


def test_compose_binds_only_to_localhost():
    ports = compose()["services"]["postgres"]["ports"]
    assert ports and all(p.startswith("127.0.0.1:") for p in ports)


def test_compose_takes_the_password_from_a_secret_file():
    svc = compose()["services"]["postgres"]
    assert "POSTGRES_PASSWORD" not in svc["environment"]
    assert svc["environment"]["POSTGRES_PASSWORD_FILE"] == "/run/secrets/pg_password"
    assert compose()["secrets"]["pg_password"]["file"].endswith("weave-data/secrets/pg_password}")


def test_compose_user_and_database_match_settings_defaults():
    env = compose()["services"]["postgres"]["environment"]
    d = PostgresSettings()
    assert (env["POSTGRES_USER"], env["POSTGRES_DB"]) == (d.user, d.database)


def test_compose_file_is_valid_for_docker():
    r = subprocess.run(["docker", "compose", "-f", str(COMPOSE), "config", "--quiet"], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
