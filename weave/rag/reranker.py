"""Re-ranker (D4: Qwen3-Reranker-0.6B).

The pinned model ships a sentence-transformers CrossEncoder config (LogitScore module, "yes" id 9693 vs "no" id
2152), so it loads as a normal CrossEncoder; no custom code is needed. Its raw score is the log-odds
logit(yes) - logit(no); sigmoid() of it is the model card's "probability of yes", a relevance between 0 and 1.
"""
import math
from typing import Protocol

from .models import RERANKER, ModelSpec

CODE_INSTRUCTION = "Given a question about a software project, judge whether the code or documentation answers it"


class Reranker(Protocol):
    def score(self, query: str, documents: list[str]) -> list[float]:
        """Relevance of each document to the query, between 0 and 1, in the same order."""
        ...


def sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    z = math.exp(x)  # avoids overflow for very negative scores
    return z / (1.0 + z)


class QwenReranker:
    """dtype float32 by default: bfloat16 measured 3.3x slower on this laptop's CPU (17.4 s vs 5.3 s per
    400-token pair, 2026-12-09), with the same scores (2.812 vs 2.815).
    instruction None = the model's own default; it beat CODE_INSTRUCTION on the RW golden set (MRR 0.965 vs 0.931)."""

    def __init__(self, instruction: str | None = None, spec: ModelSpec = RERANKER, device: str = "cpu",
                 dtype: str = "float32", batch_size: int = 8, max_length: int = 2048):
        import torch
        from sentence_transformers import CrossEncoder
        if dtype not in ("float32", "bfloat16"):
            raise ValueError("dtype must be float32 or bfloat16")
        self._instruction = instruction  # None = the model's own default instruction
        self._batch_size = batch_size
        self._model = CrossEncoder(str(spec.require()), device=device, max_length=max_length,
                                   model_kwargs={"dtype": getattr(torch, dtype)})
        self._model_id = spec.model_id

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def instruction(self) -> str | None:
        return self._instruction

    def raw_scores(self, query: str, documents: list[str]) -> list[float]:
        """Log-odds per document (unbounded)."""
        if not documents:
            return []
        kwargs = {"prompt": self._instruction} if self._instruction is not None else {}
        out = self._model.predict([(query, d) for d in documents], batch_size=self._batch_size,
                                  show_progress_bar=False, **kwargs)
        return [float(x) for x in out]

    def score(self, query: str, documents: list[str]) -> list[float]:
        return [sigmoid(x) for x in self.raw_scores(query, documents)]
