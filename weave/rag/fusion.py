"""Weighted reciprocal-rank fusion of ranked lists, remembering which lists found each chunk.

LlamaIndex's QueryFusionRetriever does not fit: in `reciprocal_rerank` mode it ignores retriever weights and keeps
no record of which retriever returned a node, and we need both (weights in RetrievalSettings, `lists` in the audit
event). The formula is the same: score = sum over lists of weight / (k + rank), rank starting at 1, k = 60.
"""
from dataclasses import dataclass

from llama_index.core.schema import NodeWithScore

RRF_K = 60


@dataclass(frozen=True)
class Fused:
    node: NodeWithScore
    score: float
    lists: tuple[str, ...]  # names of the lists that returned this chunk, in the order given to fuse()


def fuse(ranked: dict[str, list[NodeWithScore]], weights: dict[str, float], k: int = RRF_K) -> list[Fused]:
    """Best first. Equal scores keep the order in which the chunks were first seen (list order, then rank)."""
    scores: dict[str, float] = {}
    found: dict[str, NodeWithScore] = {}
    lists: dict[str, list[str]] = {}
    for name, nodes in ranked.items():
        for rank, n in enumerate(nodes, 1):
            nid = n.node.node_id
            found.setdefault(nid, n)
            scores[nid] = scores.get(nid, 0.0) + weights[name] / (k + rank)
            lists.setdefault(nid, []).append(name)
    order = sorted(scores, key=lambda nid: -scores[nid])  # sorted() is stable
    return [Fused(found[nid], scores[nid], tuple(lists[nid])) for nid in order]
