"""One knowledge table: a LlamaIndex PGVectorStore configured the way RAG-PLAN.md Appendix A.4 requires.

What this class fixes or adds on top of PGVectorStore 0.10.0 defaults (each one is tested):
- passes ready-made engines, so passwords with special characters work and never pass through str(URL);
- initialization_fail_on_error=True, so a failed CREATE TABLE/INDEX raises instead of only logging a warning;
- a cosine HNSW operator class for halfvec (the library default, halfvec_l2_ops, is unusable for its cosine query);
- JSONB metadata with b-tree indexes on the keys we filter by, and a trigram index on the symbol name.
"""
from llama_index.vector_stores.postgres import PGVectorStore
from sqlalchemy import text

from .database import Database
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
