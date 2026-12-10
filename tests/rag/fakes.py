"""Deterministic stand-ins for the real models and a helper that builds real git repositories for tests.

HashEmbedding: bag-of-words vectors (each lower-case word hashed into one of DIM buckets, then normalised), so
texts that share words are close and texts that share none are far. Behaves like an embedding model for retrieval
tests without loading 1.2 GB of weights; the real models have their own tests (test_models_real.py).
"""
import hashlib
import math
import re
import subprocess
from pathlib import Path

from llama_index.core.base.embeddings.base import BaseEmbedding
from pydantic import PrivateAttr

from weave.rag.embeddings import Embedder

DIM = 64
WORD = re.compile(r"[a-z0-9]+")


def words(text: str) -> list[str]:
    return WORD.findall(text.lower())


def bag_of_words(text: str, dim: int = DIM) -> list[float]:
    v = [0.0] * dim
    for w in words(text):
        v[int(hashlib.sha256(w.encode()).hexdigest(), 16) % dim] += 1.0
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n else [1.0 / math.sqrt(dim)] * dim


class HashEmbedding(BaseEmbedding):
    _calls: list = PrivateAttr(default_factory=list)  # every batch of texts embedded, for assertions

    def _get_text_embedding(self, text: str) -> list[float]:
        self._calls.append([text])
        return bag_of_words(text)

    def _get_text_embeddings(self, texts: list[str]) -> list[list[float]]:
        self._calls.append(list(texts))
        return [bag_of_words(t) for t in texts]

    def _get_query_embedding(self, query: str) -> list[float]:
        return bag_of_words(query)

    async def _aget_query_embedding(self, query: str) -> list[float]:
        return bag_of_words(query)

    @property
    def texts_embedded(self) -> list[str]:
        return [t for batch in self._calls for t in batch]


def fake_embedder(model_id: str = "fake-bow@1") -> Embedder:
    return Embedder(HashEmbedding(model_name=model_id, embed_batch_size=64), model_id, DIM)


class WordOverlapReranker:
    """Relevance = share of query words found in the document."""

    def __init__(self):
        self.calls: list[tuple[str, list[str]]] = []

    def score(self, query: str, documents: list[str]) -> list[float]:
        self.calls.append((query, list(documents)))
        q = set(words(query))
        return [len(q & set(words(d))) / len(q) if q else 0.0 for d in documents]


class GitFixture:
    """A real 'origin' repository on disk, plus helpers to commit to it. Clone it with GitRepo(url=str(path))."""

    def __init__(self, path: Path):
        self.path = path
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "Test")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args: str, input_bytes: bytes | None = None) -> str:
        r = subprocess.run(["git", *args], cwd=self.path, capture_output=True, input=input_bytes, timeout=60)
        if r.returncode:
            raise RuntimeError(r.stderr.decode())
        return r.stdout.decode().strip()

    def write(self, rel: str, content: str | bytes):
        f = self.path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))

    def commit(self, message: str, files: dict[str, str | bytes] | None = None, remove: list[str] = ()) -> str:
        for rel, content in (files or {}).items():
            self.write(rel, content)
        for rel in remove:
            self.git("rm", "-q", rel)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.head()

    def add_symlink(self, rel: str, target: str):
        """A symlink entry (mode 120000) in the index, without needing filesystem symlink rights on Windows."""
        blob = self.git("hash-object", "-w", "--stdin", input_bytes=target.encode())
        self.git("update-index", "--add", "--cacheinfo", f"120000,{blob},{rel}")

    def head(self, ref: str = "HEAD") -> str:
        return self.git("rev-parse", ref)

    def branch(self, name: str, start: str = "main"):
        self.git("branch", name, start)

    def checkout(self, name: str):
        self.git("checkout", "-q", name)

    def blob_sha(self, commit: str, rel: str) -> str:
        return self.git("rev-parse", f"{commit}:{rel}")
