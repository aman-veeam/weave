"""Turn search hits into one context block for a model: cited, token-bounded, marked as untrusted data."""
from collections.abc import Callable
from dataclasses import dataclass

from .retriever import Hit

ENVELOPE_SOURCE = "the WEAVE knowledge service (repository content)"


@dataclass(frozen=True)
class PackedContext:
    text: str
    used: tuple[Hit, ...]
    dropped: int      # hits left out because the budget was full
    tokens: int


def merge_adjacent(hits: list[Hit]) -> list[Hit]:
    """Join hits from the same file and commit whose line ranges touch (end + 1 == next start), keeping rank order
    by the best member. Overlapping or distant hits stay separate."""
    groups: dict[tuple, list[Hit]] = {}
    for h in hits:
        groups.setdefault((h.repo, h.branch, h.path, h.commit_sha), []).append(h)
    merged = []
    for members in groups.values():
        members.sort(key=lambda h: h.start_line)
        run = members[0]
        for h in members[1:]:
            if h.start_line == run.end_line + 1:
                run = Hit(**{**run.__dict__, "end_line": h.end_line, "text": run.text + "\n" + h.text,
                             "score": max(run.score, h.score), "fused_rank": min(run.fused_rank, h.fused_rank)})
            else:
                merged.append(run)
                run = h
        merged.append(run)
    order = {id(h): i for i, h in enumerate(hits)}
    best = {}
    for m in merged:  # rank each merged block where its best original member was
        best[id(m)] = min((order[id(h)] for h in hits if (h.repo, h.branch, h.path) == (m.repo, m.branch, m.path)
                           and m.start_line <= h.start_line <= m.end_line), default=0)
    return sorted(merged, key=lambda m: best[id(m)])


class ContextPacker:
    def __init__(self, count_tokens: Callable[[str], int], budget_tokens: int = 6000):
        if budget_tokens < 100:
            raise ValueError("budget_tokens must be at least 100")
        self._count = count_tokens
        self._budget = budget_tokens

    @property
    def budget_tokens(self) -> int:
        return self._budget

    def pack(self, hits: list[Hit]) -> PackedContext:
        from ..cell.agents import (
            wrap,  # the same untrusted-data envelope every WEAVE agent prompt uses
        )
        blocks, used, tokens = [], [], 0
        merged = merge_adjacent(hits)
        for h in merged:
            block = f"### {h.citation}\n{h.text}"
            cost = self._count(block)
            if tokens + cost > self._budget:
                continue
            blocks.append(block)
            used.append(h)
            tokens += cost
        body = "\n\n".join(blocks) if blocks else "(no matching passages)"
        return PackedContext(wrap(ENVELOPE_SOURCE, body), tuple(used), len(merged) - len(used), tokens)
