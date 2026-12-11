"""One knowledge table: a LlamaIndex PGVectorStore configured the way RAG-PLAN.md Appendix A.4 requires.

What this class fixes or adds on top of PGVectorStore 0.10.0 defaults (each one is tested):
- passes ready-made engines, so passwords with special characters work and never pass through str(URL);
- initialization_fail_on_error=True, so a failed CREATE TABLE/INDEX raises instead of only logging a warning;
- a cosine HNSW operator class for halfvec (the library default, halfvec_l2_ops, is unusable for its cosine query);
- JSONB metadata with b-tree indexes on the keys we filter by, and a trigram index on the symbol name;
- a second tsvector column, `identifier_tsv`, with identifiers split into words (migration 003, identifiers.py).
  PGVectorStore knows nothing about it, so we write it ourselves right after the chunks are added.
"""
from llama_index.core.schema import NodeWithScore, TextNode
from llama_index.vector_stores.postgres import PGVectorStore
from sqlalchemy import text

from .database import Database
from .filters import FilterBuilder
from .identifiers import identifier_text
from .settings import VectorTableSettings

FILTER_KEYS = ("repo", "branch", "source", "access_class")  # metadata keys that get a b-tree index


class VectorTable:
    def __init__(self, db: Database, settings: VectorTableSettings):
        self._db = db
        self._settings = settings
        self._store: PGVectorStore | None = None

    @property
    def settings(self) -> VectorTableSettings:
        return self._settings

    @property
    def store(self) -> PGVectorStore:
        if self._store is None:
            s = self._settings
            self._store = PGVectorStore(
                engine=self._db.engine, async_engine=self._db.async_engine,
                table_name=s.table_name, schema_name=s.schema_name, embed_dim=s.embed_dim,
                hybrid_search=True, text_search_config=s.text_search_config,
                use_jsonb=True, use_halfvec=s.use_halfvec, hnsw_kwargs=s.hnsw_kwargs,
                indexed_metadata_keys={(k, "text") for k in FILTER_KEYS},
                perform_setup=True, initialization_fail_on_error=True)
        return self._store

    def setup(self):
        """Create the schema, table and indexes if missing. Safe to call again. Needs migrations applied first."""
        missing = [e for e in ("vector", "pg_trgm") if self._db.extension_version(e) is None]
        if missing:
            raise RuntimeError(f"extensions {missing} are not installed; run `python -m weave rag-migrate` first")
        # PGVectorStore has no public setup method; _initialize() is what its add()/query() call first.
        # tests/rag/test_vector_table.py pins this behaviour, so a library change shows up as a failing test.
        self.store._initialize()
        s = self._settings
        with self._db.engine.begin() as c:
            c.execute(text(f"CREATE INDEX IF NOT EXISTS {s.physical_table_name}_symbol_trgm "
                           f"ON {s.qualified_table_name} USING gin ((metadata_->>'symbol') gin_trgm_ops)"))
            c.execute(text("SELECT knowledge.ensure_identifier_tsv(CAST(:t AS regclass))"),
                      {"t": s.qualified_table_name})

    def index_identifiers(self, nodes: list[TextNode]):
        """Fill identifier_tsv for chunks that were just added. A crash between the add and this call leaves the
        column empty; the commit is not recorded yet, so the next ingest redoes the file."""
        if not nodes:
            return
        t = self._settings.qualified_table_name
        meta = [n.metadata for n in nodes]
        words = [identifier_text(m["path"], m.get("symbol", ""), n.text) for m, n in zip(meta, nodes, strict=True)]
        with self._db.engine.begin() as c:  # repo and branch use the b-tree indexes; node_id itself has none
            c.execute(text(f"UPDATE {t} SET identifier_tsv = to_tsvector('simple', v.words) "
                           "FROM unnest(CAST(:ids AS text[]), CAST(:words AS text[])) AS v(node_id, words) "
                           f"WHERE {t}.node_id = v.node_id AND {t}.metadata_->>'repo' = ANY(CAST(:repos AS text[])) "
                           f"AND {t}.metadata_->>'branch' = ANY(CAST(:branches AS text[]))"),
                      {"ids": [n.node_id for n in nodes], "words": words,
                       "repos": sorted({m["repo"] for m in meta}), "branches": sorted({m["branch"] for m in meta})})

    def backfill_identifiers(self, batch: int = 500) -> int:
        """identifier_tsv for rows that have none (chunks indexed before migration 003). Returns how many were filled."""
        _ = self.store  # creates the table on first use
        t, filled = self._settings.qualified_table_name, 0
        while True:
            with self._db.engine.begin() as c:
                rows = c.execute(text(f"SELECT id, text, metadata_->>'path' AS path, metadata_->>'symbol' AS symbol "
                                      f"FROM {t} WHERE identifier_tsv IS NULL ORDER BY id LIMIT :n"), {"n": batch}).all()
                if not rows:
                    return filled
                c.execute(text(f"UPDATE {t} SET identifier_tsv = to_tsvector('simple', v.words) "
                               "FROM unnest(CAST(:ids AS bigint[]), CAST(:words AS text[])) AS v(id, words) "
                               f"WHERE {t}.id = v.id"),
                          {"ids": [r.id for r in rows],
                           "words": [identifier_text(r.path or "", r.symbol or "", r.text) for r in rows]})
            filled += len(rows)

    def missing_identifiers(self) -> int:
        """Rows without identifier_tsv: they cannot be found by identifier keywords until backfilled."""
        with self._db.engine.connect() as c:
            return c.execute(text(f"SELECT count(*) FROM {self._settings.qualified_table_name} "
                                  "WHERE identifier_tsv IS NULL")).scalar()

    def search_keywords(self, terms: list[str], filters: FilterBuilder, limit: int) -> list[NodeWithScore]:
        """Chunks whose identifier_tsv has any of the terms, best first. The filters are part of the same query.

        Ranked by ts_rank without length normalisation. Measured on the golden set (RAG-PLAN Appendix B), ts_rank_cd
        (cover density, flags 0 / 32 / 33) and ts_rank with length normalisation (flag 1 or 33) were never better,
        and often one question worse. Postgres has no inverse document frequency, so true BM25 is out of reach
        without a new engine; dropping question words from the query (identifiers.STOPWORDS) does the part of it
        that mattered. Ties break on the row id, so the order is the same on every run."""
        where, params = filters.sql()
        sql = (f"SELECT node_id, text, metadata_, ts_rank(identifier_tsv, q, 0) AS score "
               f"FROM {self._settings.qualified_table_name}, to_tsquery('simple', :q) AS q "
               f"WHERE identifier_tsv @@ q AND {where} ORDER BY score DESC, id LIMIT :n")
        with self._db.engine.connect() as c:
            rows = c.execute(text(sql), {**params, "q": " | ".join(terms), "n": limit}).all()
        return [NodeWithScore(node=_node(r), score=float(r.score)) for r in rows]

    def search_identifiers(self, identifiers: list[str], filters: FilterBuilder, limit: int) -> list[NodeWithScore]:
        """Chunks that contain one of the query's compound identifiers as a whole word (`authmaxloginattempts`), best
        first. The keyword list alone ranks these too low: equal-weight fusion let docs that repeat the common parts
        ("auth", "login") win over the one file that names `AUTH_MAX_LOGIN_ATTEMPTS` (RAG-PLAN Appendix B)."""
        where, params = filters.sql()
        sql = (f"SELECT node_id, text, metadata_, ts_rank(identifier_tsv, q, 0) AS score "
               f"FROM {self._settings.qualified_table_name}, to_tsquery('simple', :q) AS q "
               f"WHERE identifier_tsv @@ q AND {where} ORDER BY score DESC, id LIMIT :n")
        with self._db.engine.connect() as c:
            rows = c.execute(text(sql), {**params, "q": " | ".join(identifiers), "n": limit}).all()
        return [NodeWithScore(node=_node(r), score=float(r.score)) for r in rows]

    def chunks_of(self, filters: FilterBuilder, repos: tuple[str, ...], branch: str, commit: str,
                  paths: list[str]) -> list[TextNode]:
        """Chunks of these files, within what the filters allow (the graph list's only way in), and only while the
        branch is indexed at exactly `commit`. Not by the chunks' own commit_sha: unchanged files keep the commit they
        were last indexed at; the branch's index_state says the whole index matches the graph."""
        where, params = filters.sql()
        sql = (f"SELECT node_id, text, metadata_ FROM {self._settings.qualified_table_name} WHERE {where} "
               "AND metadata_->>'repo' = ANY(CAST(:g_repos AS text[])) AND metadata_->>'branch' = :g_branch "
               "AND EXISTS (SELECT 1 FROM knowledge.index_state s WHERE s.repo = metadata_->>'repo' "
               "AND s.branch = metadata_->>'branch' AND s.indexed_sha = :g_commit) "
               "AND metadata_->>'path' = ANY(CAST(:g_paths AS text[])) ORDER BY id")
        with self._db.engine.connect() as c:
            rows = c.execute(text(sql), {**params, "g_repos": list(repos), "g_branch": branch, "g_commit": commit,
                                         "g_paths": paths}).all()
        return [_node(r) for r in rows]

    def exists(self) -> bool:
        with self._db.engine.connect() as c:
            return bool(c.execute(text("SELECT to_regclass(:t) IS NOT NULL"),
                                  {"t": self._settings.qualified_table_name}).scalar())

    def paths(self, repo: str, branch: str) -> set[str]:
        """Distinct file paths indexed for one repo and branch."""
        _ = self.store  # creates the table on first use
        with self._db.engine.connect() as c:
            rs = c.execute(text(f"SELECT DISTINCT metadata_->>'path' AS p FROM {self._settings.qualified_table_name} "
                                "WHERE metadata_->>'repo' = :r AND metadata_->>'branch' = :b"), {"r": repo, "b": branch})
            return {r.p for r in rs}

    def row_count(self) -> int:
        with self._db.engine.connect() as c:
            return c.execute(text(f"SELECT count(*) FROM {self._settings.qualified_table_name}")).scalar()

    def index_definitions(self) -> dict[str, str]:
        """index name -> CREATE INDEX statement, for every index on this table."""
        with self._db.engine.connect() as c:
            rs = c.execute(text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :s AND tablename = :t"),
                           {"s": self._settings.schema_name, "t": self._settings.physical_table_name})
            return {r.indexname: r.indexdef for r in rs}


def _node(row) -> TextNode:
    return TextNode(id_=row.node_id, text=row.text, metadata=row.metadata_)
