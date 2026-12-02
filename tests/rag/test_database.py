"""Database: connections, versions, create/drop helpers, and passwords with special characters."""
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from weave.rag.database import Database, create_database, drop_database, new_password
from weave.rag.settings import PostgresSettings


def test_ping_reaches_the_server(fresh_db):
    assert fresh_db.ping() is True


def test_server_is_postgres_16(fresh_db):
    assert fresh_db.server_version().startswith("16.")


def test_extensions_absent_before_migrations(fresh_db):
    assert fresh_db.extension_version("vector") is None
    assert fresh_db.extension_version("pg_trgm") is None


def test_ping_is_false_when_nothing_listens(admin_settings):
    db = Database(PostgresSettings(port=1, password_file=admin_settings.password_file, connect_timeout_s=2))
    assert db.ping() is False


def test_ping_is_false_with_a_wrong_password(admin_settings, tmp_path):
    f = tmp_path / "pw"
    f.write_text("definitely-wrong", encoding="utf-8")
    assert Database(PostgresSettings(host=admin_settings.host, port=admin_settings.port, password_file=f)).ping() is False


def test_engines_are_created_once(fresh_db):
    assert fresh_db.engine is fresh_db.engine
    assert fresh_db.async_engine is fresh_db.async_engine
    assert fresh_db.async_engine.url.drivername == "postgresql+asyncpg"


def test_dispose_is_repeatable_and_engine_comes_back(fresh_db):
    first = fresh_db.engine
    fresh_db.dispose()
    fresh_db.dispose()
    assert fresh_db.engine is not first and fresh_db.ping()


def test_settings_property_returns_what_was_given(fresh_db):
    assert fresh_db.settings.database.startswith("weave_t_")


def test_create_and_drop_database(admin_db):
    name = f"weave_t_{uuid.uuid4().hex[:10]}"
    db = create_database(admin_db, name)
    try:
        assert db.settings.database == name and db.ping()
    finally:
        db.dispose()
        drop_database(admin_db, name)
    with admin_db.engine.connect() as c:
        assert c.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}).first() is None


def test_drop_database_closes_open_connections(admin_db):
    name = f"weave_t_{uuid.uuid4().hex[:10]}"
    db = create_database(admin_db, name)
    held = db.engine.connect()  # an open connection would normally block DROP DATABASE
    try:
        drop_database(admin_db, name)
    finally:
        held.invalidate()
        db.dispose()
    assert not Database(admin_db.settings.with_database(name)).ping()


def test_drop_database_refuses_its_own_database(admin_db):
    with pytest.raises(ValueError, match="refusing"):
        drop_database(admin_db, admin_db.settings.database)


@pytest.mark.parametrize("name", ["Bad", "x; DROP DATABASE postgres", ""])
def test_create_and_drop_reject_unsafe_names(admin_db, name):
    with pytest.raises(ValueError):
        create_database(admin_db, name)
    with pytest.raises(ValueError):
        drop_database(admin_db, name)


def test_new_password_is_long_random_and_url_safe():
    a, b = new_password(), new_password()
    assert a != b and len(a) == 43 and all(ch.isalnum() or ch in "-_" for ch in a)


def test_password_with_special_characters_logs_in(admin_db, fresh_db, tmp_path):
    role, pw = f"weave_t_role_{uuid.uuid4().hex[:8]}", "p@ss:w/rd%?#&= x'y"
    with admin_db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{pw.replace(chr(39), chr(39) * 2)}'"))
    try:
        f = tmp_path / "pw"
        f.write_text(pw, encoding="utf-8")
        s = PostgresSettings(host=admin_db.settings.host, port=admin_db.settings.port, database=fresh_db.settings.database,
                             user=role, password_file=f)
        db = Database(s)
        assert db.ping() is True
        db.dispose()
        # The trap Database avoids: an engine made from str(url) gets the masked password and cannot log in.
        bad = create_engine(str(s.sync_url))
        with pytest.raises(OperationalError):
            bad.connect()
        bad.dispose()
    finally:
        with admin_db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
            c.execute(text(f"DROP ROLE {role}"))
