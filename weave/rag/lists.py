"""The ranked lists we run in SQL ourselves, as LlamaIndex retrievers (the dense list is LlamaIndex's own).
Both take the access filter as a FilterBuilder and pass it into the query itself, so a chunk the
filter excludes is never read, whatever the graph or the keywords say."""
from llama_index.core.retrievers import BaseRetriever
from llama_index.core.schema import NodeWithScore, QueryBundle

from .filters import FilterBuilder
from .graph_signal import GraphSignal
from .identifiers import query_identifiers, query_terms
from .vector_table import VectorTable


class KeywordRetriever(BaseRetriever):
    """Keyword search over identifier_tsv: "restore pvc" finds `restorePvc`."""

    def __init__(self, table: VectorTable, filters: FilterBuilder, top_k: int):
        super().__init__()
        self._table, self._filters, self._top_k = table, filters, top_k

    def _retrieve(self, query_bundle: QueryBundle) -> list[NodeWithScore]:
        terms = query_terms(query_bundle.query_str)
        return self._table.search_keywords(terms, self._filters, self._top_k) if terms else []


class IdentifierRetriever(BaseRetriever):
    """Chunks that name one of the query's compound identifiers whole: `AUTH_MAX_LOGIN_ATTEMPTS`, `TokenIssuer`.
    Empty for plain-English queries, so it only speaks when the user typed a code name."""

    def __init__(self, table: VectorTable, filters: FilterBuilder, top_k: int):
        super().__init__()
        self._table, self._filters, self._top_k = table, filters, top_k

    def _retrieve(self, query_bundle: QueryBundle) -> list[NodeWithScore]:
        ids = query_identifiers(query_bundle.query_str)
        return self._table.search_identifiers(ids, self._filters, self._top_k) if ids else []


class GraphRetriever(BaseRetriever):
    """Chunks the code graph points at for the symbols in the query (see graph_signal.py for the order)."""

    def __init__(self, table: VectorTable, graph: GraphSignal, filters: FilterBuilder, top_k: int):
        super().__init__()
        self._table, self._graph, self._filters, self._top_k = table, graph, filters, top_k

    def _retrieve(self, query_bundle: QueryBundle) -> list[NodeWithScore]:
        targets = self._graph.targets(query_bundle.query_str)
        paths: dict[tuple, set[str]] = {}
        for t in targets:
            paths.setdefault((t.repos, t.branch, t.sha), set()).add(t.path)
        chunks = {scope: self._table.chunks_of(self._filters, *scope, sorted(p)) for scope, p in paths.items()}
        found: dict[str, NodeWithScore] = {}
        for t in targets:
            for node in chunks[(t.repos, t.branch, t.sha)]:
                m = node.metadata
                if m["path"] == t.path and int(m["start_line"]) <= t.line <= int(m["end_line"]):
                    found.setdefault(node.node_id, NodeWithScore(node=node, score=float(len(targets) - len(found))))
                    break
            if len(found) == self._top_k:
                break
        return list(found.values())
