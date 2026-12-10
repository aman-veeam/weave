"""Embedding model wrapper (D2: Qwen3-Embedding-0.6B through LlamaIndex HuggingFaceEmbedding).

Trap this class avoids (verified in the installed code, pinned by tests/rag/test_embeddings_model.py):
HuggingFaceEmbedding passes prompts={"query": <query_instruction or "">} to SentenceTransformer, and
SentenceTransformer only falls back to the model's own saved prompt when the key is missing or None. So leaving
query_instruction empty silently drops Qwen3's query instruction. We always pass the full prompt explicitly.
"""
import json
from dataclasses import dataclass

from llama_index.core.base.embeddings.base import BaseEmbedding

from .models import EMBEDDER, ModelSpec

OFFICIAL_TASK = "Given a web search query, retrieve relevant passages that answer the query"
CODE_TASK = "Given a question about a software project, retrieve the code or documentation that answers it"


def query_prompt(task: str) -> str:
    """Qwen3-Embedding's query format, from its model card: 'Instruct: {task}\\nQuery:{query}'."""
    if not task or "\n" in task:
        raise ValueError("task must be one non-empty line")
    return f"Instruct: {task}\nQuery:"


def saved_query_prompt(spec: ModelSpec = EMBEDDER) -> str:
    """The query prompt the model ships in config_sentence_transformers.json."""
    cfg = json.loads((spec.require() / "config_sentence_transformers.json").read_text(encoding="utf-8"))
    return cfg["prompts"]["query"]


@dataclass(frozen=True)
class Embedder:
    """A LlamaIndex embedding model plus what the index must record about it."""
    embed_model: BaseEmbedding
    model_id: str
    dim: int

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors = self.embed_model.get_text_embedding_batch(texts)
        for v in vectors:
            if len(v) != self.dim:
                raise ValueError(f"model returned {len(v)} dimensions, expected {self.dim}")
        return vectors

    def embed_query(self, query: str) -> list[float]:
        return self.embed_model.get_query_embedding(query)


def load_qwen_embedder(task: str = OFFICIAL_TASK, spec: ModelSpec = EMBEDDER, max_length: int = 8192,
                       batch_size: int = 16, device: str = "cpu", dtype: str = "float32") -> Embedder:
    """Load the pinned model from its local folder (offline). The task text only shapes QUERY vectors: documents
    are embedded without a prompt, so the stored index stays valid when the task text changes.

    task: the official instruction scored the same as CODE_TASK without re-ranking and better with it on the
    RW golden set (2026-12-09), so it is the default.

    dtype float32: the model's own default is bfloat16, which measured 4.2x slower on this laptop's CPU
    (12.2 s vs 2.9 s per 400-token chunk, 2026-12-09)."""
    import torch
    from llama_index.embeddings.huggingface import HuggingFaceEmbedding
    if dtype not in ("float32", "bfloat16"):
        raise ValueError("dtype must be float32 or bfloat16")
    model = HuggingFaceEmbedding(model_name=str(spec.require()), query_instruction=query_prompt(task),
                                 text_instruction="", max_length=max_length, embed_batch_size=batch_size,
                                 device=device, normalize=True, model_kwargs={"dtype": getattr(torch, dtype)})
    return Embedder(model, spec.model_id, model._model.get_embedding_dimension())
