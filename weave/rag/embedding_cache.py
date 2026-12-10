"""Postgres cache of embeddings: (sha256 of embedded text, model id) -> vector."""
import hashlib
import re

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, REAL

from .database import Database

HASH = re.compile(r"^[0-9a-f]{64}$")


def content_hash(embedded_text: str) -> str:
    return hashlib.sha256(embedded_text.encode("utf-8")).hexdigest()


class EmbeddingCache:
    def __init__(self, db: Database):
        self._db = db

    def get_many(self, model_id: str, hashes: list[str]) -> dict[str, list[float]]:
        wanted = sorted(set(hashes))
        for h in wanted:
            if not HASH.match(h):
                raise ValueError(f"not a sha256 hex digest: {h!r}")
        if not wanted:
            return {}
        q = text("SELECT content_hash, embedding FROM knowledge.embedding_cache "
                 "WHERE model_id = :m AND content_hash IN :hs").bindparams(bindparam("hs", expanding=True))
        with self._db.engine.connect() as c:
            return {r.content_hash: list(r.embedding) for r in c.execute(q, {"m": model_id, "hs": wanted})}

    def put_many(self, model_id: str, vectors: dict[str, list[float]]) -> int:
        """Store new vectors; existing (hash, model) rows are kept as they are. Returns rows inserted."""
        if not vectors:
            return 0
        for h, v in vectors.items():
            if not HASH.match(h):
                raise ValueError(f"not a sha256 hex digest: {h!r}")
            if not v:
                raise ValueError("empty vector")
        q = text("INSERT INTO knowledge.embedding_cache(content_hash, model_id, embedding) VALUES (:h, :m, :e) "
                 "ON CONFLICT DO NOTHING").bindparams(bindparam("e", type_=ARRAY(REAL)))
        with self._db.engine.begin() as c:
            rows = [{"h": h, "m": model_id, "e": [float(x) for x in v]} for h, v in vectors.items()]
            return sum(c.execute(q, r).rowcount for r in rows)

    def count(self, model_id: str | None = None) -> int:
        with self._db.engine.connect() as c:
            if model_id is None:
                return c.execute(text("SELECT count(*) FROM knowledge.embedding_cache")).scalar()
            return c.execute(text("SELECT count(*) FROM knowledge.embedding_cache WHERE model_id = :m"),
                             {"m": model_id}).scalar()
