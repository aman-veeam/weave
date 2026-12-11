"""Search: access filter -> ranked lists -> weighted RRF fusion -> re-rank -> top k.

The lists, each with the access filter applied inside its own query:
  dense    pgvector cosine search on the embeddings (LlamaIndex VectorIndexRetriever, which embeds the query);
  keyword  Postgres full-text on identifiers split into words (restorePvc -> restore pvc), see lists.py;
  graph    chunks that define the symbols named in the query, then their callers and callees (graph_signal.py).
The keyword list replaced LlamaIndex's sparse mode (ts_rank on the plain text column): measured better, RAG-PLAN B.
Fusion is ours (fusion.py).
"""
import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from llama_index.core import VectorStoreIndex
from llama_index.core.vector_stores.types import VectorStoreQueryMode

from .embeddings import Embedder
from .filters import FilterBuilder
from .fusion import RRF_K, Fused, fuse
from .graph_signal import GraphSignal
from .lists import GraphRetriever, IdentifierRetriever, KeywordRetriever
from .reranker import Reranker
from .vector_table import VectorTable

MAX_QUERY_CHARS = 2000


@dataclass(frozen=True)
class AccessContext:
    caller: str                     # agent name or demo-token name, for the audit log
    allow_restricted: bool = False  # restricted chunks never go to an external model
    change_id: str = ""            # WEAVE change the search was made for (audit only)
    purpose: str = ""              # context | tool | grounding | mcp | cli (audit only)


@dataclass(frozen=True)
class Hit:
    repo: str
    branch: str
    path: str
    start_line: int
    end_line: int
    symbol: str
    language: str
    source: str
    commit_sha: str
    text: str
    score: float          # re-ranker relevance 0..1, or the fusion score when re-ranking is off
    fused_rank: int       # position after fusion, before re-ranking (1 = first)
    lists: tuple[str, ...] = ()  # which ranked lists returned this chunk: dense, keyword, graph

    @property
    def citation(self) -> str:
        sym = f" ({self.symbol})" if self.symbol else ""
        return f"{self.repo}@{self.branch} {self.path}:{self.start_line}-{self.end_line} @ {self.commit_sha[:10]}{sym}"


@dataclass(frozen=True)
class RetrievalSettings:
    dense_top_k: int = 40
    sparse_top_k: int = 40
    fused_top_k: int = 40
    final_k: int = 8
    graph_top_k: int = 20
    dense_weight: float = 1.0       # RRF weight of each list; 0 switches the list off
    keyword_weight: float = 1.0
    graph_weight: float = 1.0
    identifier_weight: float = 1.0  # chunks naming a compound identifier from the query whole; empty for plain English
    rrf_k: int = RRF_K
    min_score: float | None = None  # drop hits the re-ranker scores below this ("not covered"); measured, not guessed

    def __post_init__(self):
        for name in ("dense_top_k", "sparse_top_k", "fused_top_k", "final_k", "graph_top_k"):
            if not 1 <= getattr(self, name) <= 200:
                raise ValueError(f"{name} must be between 1 and 200")
        weights = (self.dense_weight, self.keyword_weight, self.graph_weight, self.identifier_weight)
        if any(not 0.0 <= w <= 100.0 for w in weights) or not any(weights):
            raise ValueError("list weights must be between 0 and 100, and at least one above 0")
        if not 1 <= self.rrf_k <= 1000:
            raise ValueError("rrf_k must be between 1 and 1000")
        if self.min_score is not None and not 0.0 <= self.min_score <= 1.0:
            raise ValueError("min_score must be between 0 and 1")


AuditFn = Callable[..., object]


class KnowledgeRetriever:
    def __init__(self, table: VectorTable, embedder: Embedder, reranker: Reranker | None = None,
                 settings: RetrievalSettings | None = None, audit: AuditFn | None = None,
                 graph: GraphSignal | None = None):
        self._table = table
        self._embedder = embedder
        self._reranker = reranker
        self._settings = settings or RetrievalSettings()
        self._audit = audit
        self._graph = graph  # None: no code graph for this service, so no graph list
        self._index = VectorStoreIndex.from_vector_store(table.store, embed_model=embedder.embed_model)

    @property
    def settings(self) -> RetrievalSettings:
        return self._settings

    @property
    def reranks(self) -> bool:
        return self._reranker is not None

    def build_filters(self, ctx: AccessContext, repos: list[str] | None = None, branches: list[str] | None = None,
                      source: str | None = None) -> FilterBuilder:
        b = FilterBuilder()
        if not ctx.allow_restricted:
            b.not_equals("access_class", "restricted")
        if repos:
            b.one_of("repo", list(repos))
        if branches:
            b.one_of("branch", list(branches))
        if source:
            if source not in ("code", "doc", "design"):
                raise ValueError("source must be 'code', 'doc' or 'design'")
            b.equals("source", source)
        return b

    def search(self, query: str, ctx: AccessContext, *, repos: list[str] | None = None,
               branches: list[str] | None = None, source: str | None = None, k: int | None = None) -> list[Hit]:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        if len(query) > MAX_QUERY_CHARS:
            raise ValueError(f"query is longer than {MAX_QUERY_CHARS} characters")
        k = self._settings.final_k if k is None else k
        if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= 50:
            raise ValueError("k must be between 1 and 50")
        fused = self._fuse(query, self.build_filters(ctx, repos, branches, source))
        hits = self._rerank(query, fused)[:k]
        if self._audit:
            # The query text stays out of the permanent log; its sha256 links this event to the agent's transcript.
            self._audit(ctx.caller, "rag.search", ctx.change_id, purpose=ctx.purpose, query_chars=len(query),
                        query_sha256=hashlib.sha256(query.encode("utf-8")).hexdigest(), repos=repos or [],
                        branches=branches or [], source=source or "", reranked=self.reranks,
                        hits=[h.citation for h in hits], scores=[round(h.score, 4) for h in hits],
                        fused_ranks=[h.fused_rank for h in hits], lists=[list(h.lists) for h in hits])
        return hits

    def _fuse(self, query: str, builder: FilterBuilder) -> list[Fused]:
        s = self._settings
        filters = builder.build()
        ranked = {}
        if s.dense_weight:
            ranked["dense"] = self._index.as_retriever(vector_store_query_mode=VectorStoreQueryMode.DEFAULT,
                                                       similarity_top_k=s.dense_top_k, filters=filters).retrieve(query)
        if s.keyword_weight:
            ranked["keyword"] = KeywordRetriever(self._table, builder, s.sparse_top_k).retrieve(query)
        if s.graph_weight and self._graph:
            ranked["graph"] = GraphRetriever(self._table, self._graph, builder, s.graph_top_k).retrieve(query)
        if s.identifier_weight:
            ranked["identifier"] = IdentifierRetriever(self._table, builder, s.sparse_top_k).retrieve(query)
        weights = {"dense": s.dense_weight, "keyword": s.keyword_weight, "graph": s.graph_weight,
                   "identifier": s.identifier_weight}
        return fuse(ranked, weights, s.rrf_k)[:s.fused_top_k]

    def _rerank(self, query: str, fused: list[Fused]) -> list[Hit]:
        hits = [_hit(f.node, f.score, rank, f.lists) for rank, f in enumerate(fused, 1)]
        if self._reranker is None or not hits:
            return hits
        scores = self._reranker.score(query, [h.text for h in hits])
        rescored = [Hit(**{**h.__dict__, "score": sc}) for h, sc in zip(hits, scores, strict=True)]
        rescored.sort(key=lambda h: (-h.score, h.fused_rank))
        if self._settings.min_score is not None:
            rescored = [h for h in rescored if h.score >= self._settings.min_score]
        return rescored


def _hit(n, score: float, rank: int, lists: tuple[str, ...]) -> Hit:
    m = n.node.metadata
    return Hit(repo=m["repo"], branch=m["branch"], path=m["path"], start_line=int(m["start_line"]),
               end_line=int(m["end_line"]), symbol=m.get("symbol", ""), language=m.get("language", ""),
               source=m.get("source", ""), commit_sha=m["commit_sha"], text=n.node.get_content(), score=score,
               fused_rank=rank, lists=lists)
