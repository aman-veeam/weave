"""Search: access filter -> dense (pgvector) + keyword (Postgres full-text) -> RRF fusion -> re-rank -> top k.

LlamaIndex pieces and the settings they need (verified in their source):
- VectorIndexRetriever in "default" mode embeds the query; in "sparse" mode it does not embed at all;
- QueryFusionRetriever: num_queries=1 (no LLM-generated extra queries), use_async=False, and an explicit MockLLM,
  because otherwise it reads Settings.llm, which defaults to OpenAI. Fusion is rank-based (1 / (rank + 60)).
"""
import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from llama_index.core import VectorStoreIndex
from llama_index.core.llms import MockLLM
from llama_index.core.retrievers import QueryFusionRetriever
from llama_index.core.schema import NodeWithScore
from llama_index.core.vector_stores.types import VectorStoreQueryMode

from .embeddings import Embedder
from .filters import FilterBuilder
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
    min_score: float | None = None  # drop hits the re-ranker scores below this ("not covered"); measured, not guessed

    def __post_init__(self):
        for name in ("dense_top_k", "sparse_top_k", "fused_top_k", "final_k"):
            if not 1 <= getattr(self, name) <= 200:
                raise ValueError(f"{name} must be between 1 and 200")
        if self.min_score is not None and not 0.0 <= self.min_score <= 1.0:
            raise ValueError("min_score must be between 0 and 1")


AuditFn = Callable[..., object]


class KnowledgeRetriever:
    def __init__(self, table: VectorTable, embedder: Embedder, reranker: Reranker | None = None,
                 settings: RetrievalSettings | None = None, audit: AuditFn | None = None):
        self._table = table
        self._embedder = embedder
        self._reranker = reranker
        self._settings = settings or RetrievalSettings()
        self._audit = audit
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
        filters = self.build_filters(ctx, repos, branches, source).build()
        fused = self._fuse(query, filters)
        hits = self._rerank(query, fused)[:k]
        if self._audit:
            # The query text stays out of the permanent log; its sha256 links this event to the agent's transcript.
            self._audit(ctx.caller, "rag.search", ctx.change_id, purpose=ctx.purpose, query_chars=len(query),
                        query_sha256=hashlib.sha256(query.encode("utf-8")).hexdigest(), repos=repos or [],
                        branches=branches or [], source=source or "", reranked=self.reranks,
                        hits=[h.citation for h in hits], scores=[round(h.score, 4) for h in hits],
                        fused_ranks=[h.fused_rank for h in hits])
        return hits

    def _fuse(self, query: str, filters) -> list[NodeWithScore]:
        s = self._settings
        dense = self._index.as_retriever(vector_store_query_mode=VectorStoreQueryMode.DEFAULT,
                                         similarity_top_k=s.dense_top_k, filters=filters)
        sparse = self._index.as_retriever(vector_store_query_mode=VectorStoreQueryMode.SPARSE,
                                          similarity_top_k=s.sparse_top_k, sparse_top_k=s.sparse_top_k, filters=filters)
        fusion = QueryFusionRetriever([dense, sparse], mode="reciprocal_rerank", num_queries=1, use_async=False,
                                      similarity_top_k=s.fused_top_k, llm=MockLLM())
        return fusion.retrieve(query)

    def _rerank(self, query: str, fused: list[NodeWithScore]) -> list[Hit]:
        hits = [_hit(n, float(n.score or 0.0), rank) for rank, n in enumerate(fused, 1)]
        if self._reranker is None or not hits:
            return hits
        scores = self._reranker.score(query, [h.text for h in hits])
        rescored = [Hit(**{**h.__dict__, "score": sc}) for h, sc in zip(hits, scores, strict=True)]
        rescored.sort(key=lambda h: (-h.score, h.fused_rank))
        if self._settings.min_score is not None:
            rescored = [h for h in rescored if h.score >= self._settings.min_score]
        return rescored


def _hit(n: NodeWithScore, score: float, rank: int) -> Hit:
    m = n.node.metadata
    return Hit(repo=m["repo"], branch=m["branch"], path=m["path"], start_line=int(m["start_line"]),
               end_line=int(m["end_line"]), symbol=m.get("symbol", ""), language=m.get("language", ""),
               source=m.get("source", ""), commit_sha=m["commit_sha"], text=n.node.get_content(), score=score,
               fused_rank=rank)
