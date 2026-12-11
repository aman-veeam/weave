"""Wires the knowledge service together: database, vector table, models, ingestor and retriever.

Models load lazily (loading the embedder takes seconds), so commands that do not need them stay fast.
"""
from functools import cached_property

from .database import Database
from .embedding_cache import EmbeddingCache
from .embeddings import Embedder, load_qwen_embedder
from .graph_signal import GraphSignal
from .index_state import IndexStateRepository
from .ingestor import BranchReport, Ingestor, OnChange
from .migrations import Migrator
from .packer import ContextPacker, PackedContext
from .reranker import QwenReranker, Reranker
from .retriever import AccessContext, Hit, KnowledgeRetriever, RetrievalSettings
from .settings import PostgresSettings, VectorTableSettings
from .sources import Sources
from .vector_table import VectorTable


class KnowledgeService:
    def __init__(self, pg: PostgresSettings, table: VectorTableSettings | None = None,
                 retrieval: RetrievalSettings | None = None, embedder: Embedder | None = None,
                 reranker: Reranker | None = None, use_reranker: bool = True, on_change: OnChange | None = None,
                 audit=None, count_tokens=None, graph: GraphSignal | None = None):
        self._db = Database(pg)
        self._table_settings = table or VectorTableSettings()
        self._retrieval = retrieval or RetrievalSettings()
        self._embedder = embedder
        self._reranker = reranker
        self._use_reranker = use_reranker
        self._on_change = on_change
        self._audit = audit
        self._count_tokens = count_tokens  # None: the embedder's own (Qwen) tokenizer
        self._graph = graph  # None: the code graphs of the cells in cells.toml

    @property
    def db(self) -> Database:
        return self._db

    @cached_property
    def table(self) -> VectorTable:
        Migrator(self._db).migrate()
        t = VectorTable(self._db, self._table_settings)
        t.setup()
        return t

    @property
    def embedder(self) -> Embedder:
        if self._embedder is None:
            self._embedder = load_qwen_embedder()
        if self._embedder.dim != self._table_settings.embed_dim:
            raise ValueError(f"embedder has {self._embedder.dim} dimensions, table expects {self._table_settings.embed_dim}")
        return self._embedder

    @property
    def reranker(self) -> Reranker | None:
        if self._use_reranker and self._reranker is None:
            self._reranker = QwenReranker()
        return self._reranker if self._use_reranker else None

    @cached_property
    def states(self) -> IndexStateRepository:
        return IndexStateRepository(self._db)

    @cached_property
    def ingestor(self) -> Ingestor:
        return Ingestor(self.table, self.embedder, self.states, EmbeddingCache(self._db), on_change=self._on_change)

    @cached_property
    def retriever(self) -> KnowledgeRetriever:
        graph = self._graph
        if graph is None:
            from ..cell import cells
            graph = GraphSignal(cells.all_cells)
        return KnowledgeRetriever(self.table, self.embedder, self.reranker, self._retrieval, self._audit, graph)

    def ingest(self, sources: Sources, only: list[str] | None = None, fetch: bool = True,
               skip: dict[str, set[str]] | None = None) -> list[BranchReport]:
        """skip: repo -> branches owned by another source (a WEAVE cell clone owns its base branch)."""
        reports = []
        for src in sources.repos:
            if only and src.name not in only:
                continue
            reports += self.ingestor.sync_repo(src, src.git(sources.checkout_dir), fetch=fetch,
                                               skip=(skip or {}).get(src.name, set()))
        return reports

    def search(self, query: str, ctx: AccessContext, **kwargs) -> list[Hit]:
        return self.retriever.search(query, ctx, **kwargs)

    def context(self, hits: list[Hit], budget_tokens: int = 6000) -> PackedContext:
        count = self._count_tokens
        if count is None:
            tokenizer = self.embedder.embed_model._model.tokenizer
            count = lambda s: len(tokenizer.encode(s, add_special_tokens=False))
        return ContextPacker(count, budget_tokens).pack(hits)

    def close(self):
        self._db.dispose()
