"""Migrator: order, idempotency, checksums, atomic failure, and the real migration 001."""
import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from weave.rag.migrations import MIGRATIONS_DIR, Migration, MigrationError, Migrator


def write(d, name, sql):
    (d / name).write_text(sql, encoding="utf-8")


def tables(db, schema="knowledge"):
    with db.engine.connect() as c:
        return {r[0] for r in c.execute(text("SELECT table_name FROM information_schema.tables WHERE table_schema = :s"),
                                        {"s": schema})}


# ---- the real migrations ---------------------------------------------------------------------------------------

def test_real_migrations_apply_then_are_a_no_op(fresh_db):
    m = Migrator(fresh_db)
    assert m.migrate() == [1, 2, 3, 4]
    assert m.migrate() == []
    assert m.migrate() == []
    assert set(m.applied()) == {1, 2, 3, 4}


def test_real_migration_installs_pinned_extensions(migrated_db):
    assert migrated_db.extension_version("vector") == "0.8.1"
    assert migrated_db.extension_version("pg_trgm") == "1.6"


def test_real_migration_creates_tables(migrated_db):
    assert {"schema_migrations", "index_state", "embedding_cache", "semantic_cache"} <= tables(migrated_db)


def test_migration_003_adds_the_identifier_column_to_an_existing_chunk_table(fresh_db, tmp_path):
    for f in sorted(MIGRATIONS_DIR.glob("00[12]_*.sql")):
        (tmp_path / f.name).write_bytes(f.read_bytes())
    assert Migrator(fresh_db, tmp_path).migrate() == [1, 2]
    with fresh_db.engine.begin() as c:  # the table LlamaIndex made before this migration existed
        c.execute(text("CREATE TABLE knowledge.data_code_chunks (id bigserial PRIMARY KEY, text varchar, metadata_ jsonb)"))
    assert Migrator(fresh_db).migrate() == [3, 4]
    with fresh_db.engine.connect() as c:
        assert c.execute(text("SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attname = 'identifier_tsv' "
                              "AND attrelid = 'knowledge.data_code_chunks'::regclass")).scalar() == "tsvector"
        assert "USING gin (identifier_tsv)" in c.execute(text(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'data_code_chunks_identifier_tsv_idx'")).scalar()


def test_migration_003_on_a_fresh_database_only_defines_the_function(migrated_db):
    assert tables(migrated_db) == {"schema_migrations", "index_state", "embedding_cache", "semantic_cache"}
    with migrated_db.engine.connect() as c:
        assert c.execute(text("SELECT to_regprocedure('knowledge.ensure_identifier_tsv(regclass)') IS NOT NULL")).scalar()


def test_bookkeeping_row_records_name_and_checksum(migrated_db):
    with migrated_db.engine.connect() as c:
        rows = c.execute(text("SELECT version, name, sha256 FROM knowledge.schema_migrations ORDER BY version")).all()
    real = Migrator(migrated_db).available()
    assert [(r.version, r.name, r.sha256) for r in rows] == [(m.version, m.name, m.sha256) for m in real]
    assert [r.name for r in rows] == ["001_extensions_and_index_state.sql", "002_embedding_cache.sql", "003_identifier_tsv.sql",
                                     "004_semantic_cache.sql"]


def test_real_migration_files_are_well_named():
    names = sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))
    assert names == ["001_extensions_and_index_state.sql", "002_embedding_cache.sql", "003_identifier_tsv.sql",
                    "004_semantic_cache.sql"]


# ---- the Migrator mechanics, on temporary migration folders ---------------------------------------------------

def test_applies_in_number_order_not_name_order(fresh_db, tmp_path):
    write(tmp_path, "010_second.sql", "INSERT INTO knowledge.t VALUES (2);")
    write(tmp_path, "002_first.sql", "CREATE TABLE knowledge.t(v int); INSERT INTO knowledge.t VALUES (1);")
    assert Migrator(fresh_db, tmp_path).migrate() == [2, 10]
    with fresh_db.engine.connect() as c:
        assert [r[0] for r in c.execute(text("SELECT v FROM knowledge.t ORDER BY v"))] == [1, 2]


def test_only_new_files_are_applied_later(fresh_db, tmp_path):
    write(tmp_path, "001_a.sql", "CREATE TABLE knowledge.a(x int);")
    m = Migrator(fresh_db, tmp_path)
    assert m.migrate() == [1]
    write(tmp_path, "002_b.sql", "CREATE TABLE knowledge.b(x int);")
    assert m.migrate() == [2]
    assert {"a", "b"} <= tables(fresh_db)


def test_changed_applied_file_is_refused(fresh_db, tmp_path):
    write(tmp_path, "001_a.sql", "CREATE TABLE knowledge.a(x int);")
    m = Migrator(fresh_db, tmp_path)
    m.migrate()
    write(tmp_path, "001_a.sql", "CREATE TABLE knowledge.a(x int, y int);")
    with pytest.raises(MigrationError, match="changed after it was applied"):
        m.migrate()


def test_failing_migration_leaves_nothing_behind(fresh_db, tmp_path):
    write(tmp_path, "001_ok.sql", "CREATE TABLE knowledge.ok(x int);")
    write(tmp_path, "002_bad.sql", "CREATE TABLE knowledge.half(x int); THIS IS NOT SQL;")
    m = Migrator(fresh_db, tmp_path)
    with pytest.raises(ProgrammingError):
        m.migrate()
    assert set(m.applied()) == {1}               # 001 committed, 002 not recorded
    assert "half" not in tables(fresh_db)        # and 002's first statement was rolled back with it
    (tmp_path / "002_bad.sql").write_text("CREATE TABLE knowledge.half(x int);", encoding="utf-8")
    assert m.migrate() == [2]                    # fixed file applies on the next run


@pytest.mark.parametrize("name", ["1_short.sql", "001-dash.sql", "001_Upper.sql", "abc_x.sql", "001_.sql"])
def test_badly_named_sql_file_is_refused(fresh_db, tmp_path, name):
    write(tmp_path, name, "SELECT 1;")
    with pytest.raises(MigrationError, match="bad migration file name"):
        Migrator(fresh_db, tmp_path).available()


def test_duplicate_numbers_are_refused(fresh_db, tmp_path):
    write(tmp_path, "001_a.sql", "SELECT 1;")
    write(tmp_path, "001_b.sql", "SELECT 1;")
    with pytest.raises(MigrationError, match="duplicate"):
        Migrator(fresh_db, tmp_path).available()


def test_non_sql_files_are_ignored(fresh_db, tmp_path):
    write(tmp_path, "README.md", "notes")
    write(tmp_path, "001_a.sql", "SELECT 1;")
    assert [m.version for m in Migrator(fresh_db, tmp_path).available()] == [1]


def test_empty_folder_applies_nothing(fresh_db, tmp_path):
    assert Migrator(fresh_db, tmp_path).migrate() == []


def test_migration_checksum_is_sha256_of_the_text():
    import hashlib
    assert Migration(1, "001_a.sql", "SELECT 1;").sha256 == hashlib.sha256(b"SELECT 1;").hexdigest()


def test_directory_property(fresh_db, tmp_path):
    assert Migrator(fresh_db, tmp_path).directory == tmp_path
    assert Migrator(fresh_db).directory == MIGRATIONS_DIR
