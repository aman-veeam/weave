"""Retrieval quality on a golden question set: recall@1, recall@5, MRR@10 and latency per query.

A golden question names the file that answers it (and optionally the repo and the branches it exists on). A hit
counts when its path matches and, if given, its repo and branch match too.
"""
import statistics
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .retriever import AccessContext, KnowledgeRetriever


@dataclass(frozen=True)
class GoldenQuestion:
    question: str
    paths: tuple[str, ...]
    repo: str | None = None
    branches: tuple[str, ...] | None = None

    def matches(self, repo: str, branch: str, path: str) -> bool:
        return (path in self.paths and (self.repo is None or repo == self.repo)
                and (self.branches is None or branch in self.branches))


@dataclass
class EvalResult:
    label: str
    ranks: dict[str, int | None] = field(default_factory=dict)  # question -> 1-based rank of first correct hit
    latencies_s: list[float] = field(default_factory=list)

    def recall_at(self, k: int) -> float:
        return sum(1 for r in self.ranks.values() if r is not None and r <= k) / len(self.ranks)

    @property
    def mrr(self) -> float:
        return sum(1 / r for r in self.ranks.values() if r is not None) / len(self.ranks)

    @property
    def median_latency_s(self) -> float:
        return statistics.median(self.latencies_s)

    @property
    def misses(self) -> list[str]:
        return [q for q, r in self.ranks.items() if r is None or r > 5]

    def summary(self) -> str:
        return (f"{self.label}: recall@1 {self.recall_at(1):.2f}  recall@5 {self.recall_at(5):.2f}  MRR@10 {self.mrr:.3f}  "
                f"median latency {self.median_latency_s:.2f}s  ({len(self.ranks)} questions)")


def load_golden(path: Path) -> list[GoldenQuestion]:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    out = []
    for q in raw["questions"]:
        paths = q["path"] if isinstance(q["path"], list) else [q["path"]]
        branches = tuple(q["branches"]) if "branches" in q else None
        out.append(GoldenQuestion(q["question"], tuple(paths), q.get("repo"), branches))
    if len({q.question for q in out}) != len(out):
        raise ValueError(f"duplicate questions in {path}")
    return out


def evaluate(retriever: KnowledgeRetriever, questions: list[GoldenQuestion], label: str, k: int = 10,
             scope: list[str] | None = None) -> EvalResult:
    """scope: search each question in its own repo when it names one, else in these repos (as a cell searches its
    repo). None searches everything."""
    result = EvalResult(label)
    ctx = AccessContext(caller="evaluation")
    for q in questions:
        t = time.perf_counter()
        repos = None if scope is None else ([q.repo] if q.repo else scope)
        hits = retriever.search(q.question, ctx, repos=repos, k=k)
        result.latencies_s.append(time.perf_counter() - t)
        result.ranks[q.question] = next((i for i, h in enumerate(hits, 1) if q.matches(h.repo, h.branch, h.path)), None)
    return result
