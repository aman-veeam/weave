"""PostgresSettings and VectorTableSettings: validation, URLs, password handling. No database needed."""
import dataclasses
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from weave.rag.settings import (
    PostgresSettings,
    VectorTableSettings,
    check_identifier,
    default_password_file,
)


@pytest.fixture
def pw_file(tmp_path):
    f = tmp_path / "pg_password"
    f.write_text("s3cret\n", encoding="utf-8")
    return f


# ---- check_identifier ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["a", "weave_knowledge", "_x1", "a" * 63])
def test_identifier_accepts_lower_case_names(name):
    assert check_identifier(name, "x") == name


@pytest.mark.parametrize("name", ["", "A", "1abc", "a-b", "a b", "a;drop", "a" * 64, "naïve", None, 5])
def test_identifier_rejects_unsafe_names(name):
    with pytest.raises(ValueError):
        check_identifier(name, "x")


# ---- PostgresSettings -----------------------------------------------------------------------------------------

def test_defaults(pw_file):
    s = PostgresSettings(password_file=pw_file)
    assert (s.host, s.port, s.database, s.user, s.connect_timeout_s) == ("127.0.0.1", 5432, "weave_knowledge", "weave", 5)


def test_default_password_file_is_under_weave_data():
    assert PostgresSettings().password_file == default_password_file()
    assert default_password_file().parts[-2:] == ("secrets", "pg_password")


def test_settings_are_read_only(pw_file):
    s = PostgresSettings(password_file=pw_file)
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.port = 1


@pytest.mark.parametrize("port", [0, 65536, -1, "5432", 5432.0, True])
def test_rejects_bad_port(port):
    with pytest.raises(ValueError):
        PostgresSettings(port=port)


@pytest.mark.parametrize("field,value", [("database", "Bad-Name"), ("user", "x;y"), ("host", ""), ("host", "  "),
                                         ("connect_timeout_s", 0)])
def test_rejects_bad_fields(field, value):
    with pytest.raises(ValueError):
        PostgresSettings(**{field: value})


def test_with_database_returns_a_changed_copy(pw_file):
    s = PostgresSettings(password_file=pw_file)
    t = s.with_database("other_db")
    assert t.database == "other_db" and s.database == "weave_knowledge" and t.password_file == s.password_file


def test_with_database_validates():
    with pytest.raises(ValueError):
        PostgresSettings().with_database("DROP")


def test_password_is_read_and_stripped(pw_file):
    assert PostgresSettings(password_file=pw_file).password == "s3cret"


def test_missing_password_file_says_how_to_fix(tmp_path):
    with pytest.raises(FileNotFoundError, match="rag-secret"):
        _ = PostgresSettings(password_file=tmp_path / "nope").password


def test_empty_password_file_is_rejected(tmp_path):
    f = tmp_path / "pw"
    f.write_text("  \n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        _ = PostgresSettings(password_file=f).password


def test_urls_use_the_right_drivers(pw_file):
    s = PostgresSettings(host="db.local", port=6000, database="kb", user="u", password_file=pw_file)
    assert s.sync_url.drivername == "postgresql+psycopg2"
    assert s.async_url.drivername == "postgresql+asyncpg"
    for u in (s.sync_url, s.async_url):
        assert (u.host, u.port, u.database, u.username, u.password) == ("db.local", 6000, "kb", "u", "s3cret")


def test_special_character_password_survives_url_round_trip(tmp_path):
    raw = "p@ss:w/rd%?#'\"&= x"
    f = tmp_path / "pw"
    f.write_text(raw, encoding="utf-8")
    url = PostgresSettings(password_file=f).sync_url
    assert url.password == raw
    assert make_url(url.render_as_string(hide_password=False)).password == raw


def test_str_of_url_hides_the_password(pw_file):
    # This is WHY VectorTable hands PGVectorStore ready-made engines: PGVectorStore calls str(connection_string),
    # and str() of a SQLAlchemy URL masks the password, so a URL object passed there would not authenticate.
    url = PostgresSettings(password_file=pw_file).sync_url
    assert "s3cret" not in str(url) and "***" in str(url)


def test_from_env_defaults(monkeypatch):
    for k in ("WEAVE_PG_HOST", "WEAVE_PG_PORT", "WEAVE_PG_DATABASE", "WEAVE_PG_USER", "WEAVE_PG_PASSWORD_FILE"):
        monkeypatch.delenv(k, raising=False)
    assert PostgresSettings.from_env() == PostgresSettings()


def test_from_env_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("WEAVE_PG_HOST", "10.0.0.5")
    monkeypatch.setenv("WEAVE_PG_PORT", "6543")
    monkeypatch.setenv("WEAVE_PG_DATABASE", "kb_two")
    monkeypatch.setenv("WEAVE_PG_USER", "reader")
    monkeypatch.setenv("WEAVE_PG_PASSWORD_FILE", str(tmp_path / "pw"))
    s = PostgresSettings.from_env()
    assert (s.host, s.port, s.database, s.user, s.password_file) == ("10.0.0.5", 6543, "kb_two", "reader", tmp_path / "pw")


@pytest.mark.parametrize("port", ["abc", "-1", "5432 ", ""])
def test_from_env_rejects_non_numeric_port(monkeypatch, port):
    monkeypatch.setenv("WEAVE_PG_PORT", port)
    with pytest.raises(ValueError):
        PostgresSettings.from_env()


# ---- VectorTableSettings --------------------------------------------------------------------------------------

def test_table_defaults_match_the_plan():
    s = VectorTableSettings()
    assert (s.table_name, s.schema_name, s.embed_dim, s.text_search_config, s.use_halfvec) == \
        ("code_chunks", "knowledge", 1024, "simple", True)


def test_table_names():
    s = VectorTableSettings(table_name="design_chunks")
    assert s.physical_table_name == "data_design_chunks"
    assert s.qualified_table_name == "knowledge.data_design_chunks"
    assert s.embedding_index_name == "data_design_chunks_embedding_idx"


def test_with_table_returns_a_changed_copy():
    s = VectorTableSettings()
    assert s.with_table("other").table_name == "other" and s.table_name == "code_chunks"


@pytest.mark.parametrize("halfvec,op", [(True, "halfvec_cosine_ops"), (False, "vector_cosine_ops")])
def test_hnsw_uses_a_cosine_operator_class(halfvec, op):
    assert VectorTableSettings(use_halfvec=halfvec).hnsw_dist_method == op


def test_hnsw_kwargs_is_a_fresh_dict_each_time():
    s = VectorTableSettings()
    first = s.hnsw_kwargs
    first.pop("hnsw_m")  # PGVectorStore does exactly this to the dict it receives
    assert s.hnsw_kwargs == {"hnsw_m": 16, "hnsw_ef_construction": 64, "hnsw_ef_search": 40,
                             "hnsw_dist_method": "halfvec_cosine_ops"}


@pytest.mark.parametrize("kwargs", [{"table_name": "Bad"}, {"schema_name": "a.b"}, {"text_search_config": "german"},
                                    {"embed_dim": 0}, {"embed_dim": 4001}, {"embed_dim": 2001, "use_halfvec": False},
                                    {"hnsw_m": 0}, {"hnsw_ef_search": -5}, {"embed_dim": 3.0}])
def test_table_settings_reject_bad_values(kwargs):
    with pytest.raises(ValueError):
        VectorTableSettings(**kwargs)


@pytest.mark.parametrize("dim,halfvec", [(4000, True), (2000, False), (1, True)])
def test_table_settings_accept_dimension_limits(dim, halfvec):
    assert VectorTableSettings(embed_dim=dim, use_halfvec=halfvec).embed_dim == dim


def test_password_file_accepts_str_and_stores_path(tmp_path):
    assert isinstance(PostgresSettings(password_file=str(tmp_path / "pw")).password_file, Path)
