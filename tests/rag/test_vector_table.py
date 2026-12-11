"""VectorTable on real Postgres: table shape, indexes, dense + keyword search, filters, delete, and the
PGVectorStore 0.10.0 behaviours that RAG-PLAN.md Appendix A.7.1 said to verify (each pinned by a test here)."""
import logging

import pytest
from llama_index.core.schema import NodeRelationship, RelatedNodeInfo, TextNode
from llama_index.core.vector_stores.types import (
    FilterOperator,
    MetadataFilter,
    MetadataFilters,
    VectorStoreQuery,
    VectorStoreQueryMode,
)
from llama_index.vector_stores.postgres import PGVectorStore
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DataError, OperationalError

from weave.rag.database import Database
from weave.rag.filters import FilterBuilder
from weave.rag.settings import PostgresSettings, VectorTableSettings
from weave.rag.vector_table import FILTER_KEYS, VectorTable

DIM = 3  # tiny vectors keep the tests readable; one test below checks the real 1024


def node(nid, body, vec, doc="doc1", **meta):
    n = TextNode(id_=nid, text=body, embedding=vec,
                 metadata={"repo": "r1", "branch": "main", "source": "code", "access_class": "normal", **meta})
    n.relationships[NodeRelationship.SOURCE] = RelatedNodeInfo(node_id=doc)
    return n


@pytest.fixture
def table(migrated_db):
    t = VectorTable(migrated_db, VectorTableSettings(table_name="test_chunks", embed_dim=DIM))
    t.setup()
    return t


def dense(t, vec, k=10, filters=None):
    r = t.store.query(VectorStoreQuery(query_embedding=vec, similarity_top_k=k, filters=filters,
                                       mode=VectorStoreQueryMode.DEFAULT))
    return [n.node_id for n in r.nodes]


def sparse(t, q, k=10, filters=None):
    r = t.store.query(VectorStoreQuery(query_str=q, sparse_top_k=k, similarity_top_k=k, filters=filters,
                                       mode=VectorStoreQueryMode.SPARSE))
    return [n.node_id for n in r.nodes]


def column_types(db, s: VectorTableSettings):
    with db.engine.connect() as c:
        rs = c.execute(text("SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                            "WHERE a.attrelid = CAST(:t AS regclass) AND a.attnum > 0 AND NOT a.attisdropped"),
                       {"t": s.qualified_table_name})
        return dict(rs.all())


def plan(db, sql):
    with db.engine.begin() as c:
        c.execute(text("SET LOCAL enable_seqscan = off"))  # if the index CAN serve the query, the planner must use it
        return "\n".join(r[0] for r in c.execute(text("EXPLAIN " + sql)))


# ---- setup and table shape -------------------------------------------------------------------------------------

def test_setup_creates_the_table(table):
    assert table.exists() and table.row_count() == 0


def test_column_types(table, migrated_db):
    assert column_types(migrated_db, table.settings) == {
        "id": "bigint", "text": "character varying", "metadata_": "jsonb", "node_id": "character varying",
        "embedding": "halfvec(3)", "text_search_tsv": "tsvector", "identifier_tsv": "tsvector"}


def test_real_dimension_table_uses_halfvec_1024(migrated_db):
    t = VectorTable(migrated_db, VectorTableSettings(table_name="real_dim"))
    t.setup()
    assert column_types(migrated_db, t.settings)["embedding"] == "halfvec(1024)"


def test_full_text_column_uses_the_simple_config(table, migrated_db):
    with migrated_db.engine.connect() as c:
        expr = c.execute(text("SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d JOIN pg_attribute a "
                              "ON a.attrelid = d.adrelid AND a.attnum = d.adnum WHERE d.adrelid = CAST(:t AS regclass) "
                              "AND a.attname = 'text_search_tsv'"), {"t": table.settings.qualified_table_name}).scalar()
    assert expr == "to_tsvector('simple'::regconfig, (text)::text)"


def test_indexes(table):
    defs = table.index_definitions()
    hnsw = defs["data_test_chunks_embedding_idx"]
    assert "USING hnsw (embedding halfvec_cosine_ops)" in hnsw and "m='16'" in hnsw and "ef_construction='64'" in hnsw
    assert "USING gin (text_search_tsv)" in defs["test_chunks_idx"]
    assert "gin_trgm_ops" in defs["data_test_chunks_symbol_trgm"]
    assert "USING gin (identifier_tsv)" in defs["data_test_chunks_identifier_tsv_idx"]
    for key in FILTER_KEYS:
        assert f"((metadata_ ->> '{key}'::text))" in defs[f"test_chunks_idx_{key}_text"]


def test_setup_twice_changes_nothing(table, migrated_db):
    before = table.index_definitions()
    again = VectorTable(migrated_db, table.settings)
    again.setup()
    assert again.index_definitions() == before


def test_setup_marks_the_store_initialized(table):
    # VectorTable.setup relies on the private PGVectorStore._initialize(); this pins that it still works.
    assert table.store._is_initialized is True


def test_setup_needs_migrations_first(fresh_db):
    with pytest.raises(RuntimeError, match="rag-migrate"):
        VectorTable(fresh_db, VectorTableSettings(table_name="x", embed_dim=DIM)).setup()


def test_setup_errors_are_raised_not_logged(admin_settings):
    gone = Database(PostgresSettings(host=admin_settings.host, port=admin_settings.port, database="weave_does_not_exist",
                                     password_file=admin_settings.password_file))
    t = VectorTable(gone, VectorTableSettings(embed_dim=DIM))
    with pytest.raises(OperationalError):
        t.store._initialize()
    gone.dispose()


def test_library_default_only_logs_setup_errors(admin_settings, caplog):
    # The reason VectorTable sets initialization_fail_on_error=True.
    gone = Database(PostgresSettings(host=admin_settings.host, port=admin_settings.port, database="weave_does_not_exist",
                                     password_file=admin_settings.password_file))
    store = PGVectorStore(engine=gone.engine, async_engine=gone.async_engine, table_name="x", embed_dim=DIM)
    with caplog.at_level(logging.WARNING):
        store._initialize()  # no exception
    assert "PG Setup: Error creating" in caplog.text and store._is_initialized is True
    gone.dispose()


def test_library_default_halfvec_index_is_l2(migrated_db):
    # The reason VectorTableSettings passes halfvec_cosine_ops: without it the library builds an L2 index...
    store = PGVectorStore(engine=migrated_db.engine, async_engine=migrated_db.async_engine, table_name="l2_default",
                          embed_dim=DIM, use_halfvec=True, initialization_fail_on_error=True,
                          hnsw_kwargs={"hnsw_m": 16, "hnsw_ef_construction": 64, "hnsw_ef_search": 40})
    store._initialize()
    with migrated_db.engine.connect() as c:
        idx = c.execute(text("SELECT indexdef FROM pg_indexes WHERE indexname = 'data_l2_default_embedding_idx'")).scalar()
    assert "halfvec_l2_ops" in idx
    # ...while its query orders by cosine distance (<=>), which an L2 index cannot serve:
    sql = str(store._build_query([0.1] * DIM, 5).compile(dialect=postgresql.dialect()))
    assert "<=>" in sql
    assert "data_l2_default_embedding_idx" not in plan(
        migrated_db, "SELECT id FROM public.data_l2_default ORDER BY embedding <=> '[1,0,0]'::halfvec LIMIT 3")


def test_cosine_query_uses_our_hnsw_index(table, migrated_db):
    table.store.add([node("a", "alpha", [1, 0, 0])])
    p = plan(migrated_db, f"SELECT id FROM {table.settings.qualified_table_name} "
                          "ORDER BY embedding <=> '[1,0,0]'::halfvec LIMIT 3")
    assert "data_test_chunks_embedding_idx" in p


# ---- dense (vector) search -------------------------------------------------------------------------------------

def test_dense_search_ranks_by_cosine_similarity(table):
    table.store.add([node("x", "x", [1, 0, 0]), node("xy", "xy", [1, 1, 0]), node("z", "z", [0, 0, 1])])
    assert dense(table, [1, 0.1, 0]) == ["x", "xy", "z"]
    assert dense(table, [0, 0, 1], k=1) == ["z"]


def test_dense_search_returns_text_and_metadata(table):
    table.store.add([node("a", "def restore_pvc(): ...", [1, 0, 0], path="src/pvc.py", start_line=3)])
    r = table.store.query(VectorStoreQuery(query_embedding=[1, 0, 0], similarity_top_k=1))
    n = r.nodes[0]
    assert n.get_content() == "def restore_pvc(): ..."
    assert (n.metadata["path"], n.metadata["start_line"], n.ref_doc_id) == ("src/pvc.py", 3, "doc1")
    assert r.similarities[0] == pytest.approx(1.0, abs=1e-3)


def test_dense_search_applies_filters(table):
    table.store.add([node("a1", "a", [1, 0, 0], repo="a"), node("b1", "b", [1, 0, 0], repo="b")])
    assert dense(table, [1, 0, 0], filters=FilterBuilder().equals("repo", "b").build()) == ["b1"]


def test_restricted_chunks_can_be_excluded(table):
    table.store.add([node("ok", "x", [1, 0, 0]), node("secret", "x", [1, 0, 0], access_class="restricted")])
    assert dense(table, [1, 0, 0], filters=FilterBuilder().not_equals("access_class", "restricted").build()) == ["ok"]


# ---- keyword (full-text) search: the facts the plan relies on --------------------------------------------------

@pytest.fixture
def words(table):
    v = [1, 0, 0]
    table.store.add([node("camel", "class RestoreJob: pass", v), node("snake", "def restore_pvc(): pass", v),
                     node("mixed", "restorePvc()", v), node("path", "see src/restore/k8s/pvc.py", v),
                     node("plural", "it restores data", v)])
    return table


@pytest.mark.parametrize("query,expected", [
    ("RestoreJob", {"camel"}), ("restorejob", {"camel"}),            # lower-cased, case-insensitive
    ("restore_pvc", {"snake"}),                                      # underscore names match as a phrase
    ("restorePvc", {"mixed"}),
    ("restores", {"plural"}),
])
def test_keyword_search_finds_identifiers(words, query, expected):
    assert set(sparse(words, query)) == expected


def test_keyword_search_does_not_stem(words):
    assert "plural" not in sparse(words, "restore")  # "simple" config: restores != restore


def test_keyword_search_does_not_split_camel_case(words):
    # Known gap from RAG-PLAN.md Appendix A.6.2: "restore pvc" finds restore_pvc but not restorePvc.
    hits = set(sparse(words, "restore pvc"))
    assert "snake" in hits and "mixed" not in hits


def test_keyword_search_does_not_match_inside_paths(words):
    # Postgres keeps src/restore/k8s/pvc.py as ONE token, so a file-name query does not match it.
    assert "path" not in sparse(words, "pvc.py")
    # Even the exact path misses: the library strips "/" from the query (src|restore|k8s|pvc.py), so only the
    # word "restore" matches, in the restore_pvc chunk.
    assert set(sparse(words, "src/restore/k8s/pvc.py")) == {"snake"}


def test_keyword_search_with_only_punctuation_returns_nothing(words):
    assert sparse(words, "!!! ???") == []


def test_keyword_search_applies_filters(table):
    v = [1, 0, 0]
    table.store.add([node("a1", "snapshot restore", v, repo="a"), node("b1", "snapshot restore", v, repo="b")])
    assert set(sparse(table, "snapshot")) == {"a1", "b1"}
    assert sparse(table, "snapshot", filters=FilterBuilder().equals("repo", "a").build()) == ["a1"]


# ---- filters: the two library traps and our fix ----------------------------------------------------------------

@pytest.fixture
def branches(table):
    table.store.add([node("m", "x", [1, 0, 0], branch="main"), node("y", "x", [1, 0, 0], branch="2024")])
    return table


def test_library_eq_filter_crashes_on_numeric_looking_values(branches):
    raw = MetadataFilters(filters=[MetadataFilter(key="branch", value="2024", operator=FilterOperator.EQ)])
    with pytest.raises(DataError, match="double precision"):
        dense(branches, [1, 0, 0], filters=raw)


def test_our_equals_compares_numeric_looking_values_as_text(branches):
    assert dense(branches, [1, 0, 0], filters=FilterBuilder().equals("branch", "2024").build()) == ["y"]
    assert dense(branches, [1, 0, 0], filters=FilterBuilder().not_equals("branch", "2024").build()) == ["m"]


def test_library_filters_are_open_to_sql_injection(table):
    table.store.add([node("a1", "x", [1, 0, 0], repo="a"), node("b1", "x", [1, 0, 0], repo="b")])
    raw = MetadataFilters(filters=[MetadataFilter(key="repo", value="nope' OR '1'='1", operator=FilterOperator.EQ)])
    assert set(dense(table, [1, 0, 0], filters=raw)) == {"a1", "b1"}  # the injected OR returned everything
    with pytest.raises(ValueError):
        FilterBuilder().equals("repo", "nope' OR '1'='1")             # our builder refuses the value


def test_one_of_matches_any_listed_value(table):
    table.store.add([node(f"n{r}", "x", [1, 0, 0], repo=r) for r in ("a", "b", "c")])
    assert set(dense(table, [1, 0, 0], filters=FilterBuilder().one_of("repo", ["a", "c"]).build())) == {"na", "nc"}


def test_not_equals_excludes_rows_without_the_key(table):
    n = TextNode(id_="nokey", text="x", embedding=[1, 0, 0], metadata={})
    table.store.add([n, node("other", "x", [1, 0, 0], access_class="normal")])
    assert dense(table, [1, 0, 0], filters=FilterBuilder().not_equals("access_class", "restricted").build()) == ["other"]


# ---- delete and symbol lookup ----------------------------------------------------------------------------------

def test_delete_removes_only_that_document(table):
    table.store.add([node("a1", "x", [1, 0, 0], doc="fileA"), node("a2", "y", [0, 1, 0], doc="fileA"),
                     node("b1", "z", [0, 0, 1], doc="fileB")])
    table.store.delete("fileA")
    assert table.row_count() == 1 and dense(table, [1, 1, 1]) == ["b1"]


def test_symbol_trigram_lookup_tolerates_typos_and_uses_its_index(table, migrated_db):
    table.store.add([node("s", "x", [1, 0, 0], symbol="restore.k8s.pvc.restore_pvc"),
                     node("t", "x", [1, 0, 0], symbol="restore.k8s.snapshots.list_snapshots")])
    q = (f"SELECT node_id FROM {table.settings.qualified_table_name} "
         "WHERE (metadata_->>'symbol') % 'restor_pvc' ORDER BY similarity(metadata_->>'symbol', 'restor_pvc') DESC")
    with migrated_db.engine.begin() as c:
        c.execute(text("SET LOCAL pg_trgm.similarity_threshold = 0.2"))
        assert [r[0] for r in c.execute(text(q))] == ["s"]
    assert "data_test_chunks_symbol_trgm" in plan(migrated_db, q)


def test_store_property_is_created_once(table):
    assert table.store is table.store
