"""Which commit of which repo/branch is searchable, and which embedding model produced its vectors."""
import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text

from .database import Database

SHA = re.compile(r"^([0-9a-f]{40}|[0-9a-f]{64})$")  # git SHA-1 or SHA-256 object id, lower case


@dataclass(frozen=True)
class IndexState:
    repo: str
    branch: str
    indexed_sha: str
    model_id: str
    updated_at: datetime | None = None  # set by the database

    def __post_init__(self):
        for name in ("repo", "branch", "model_id"):
            v = getattr(self, name)
            if not isinstance(v, str) or not 1 <= len(v) <= 200:
                raise ValueError(f"{name} must be a string of 1 to 200 characters")
        if not isinstance(self.indexed_sha, str) or not SHA.match(self.indexed_sha):
            raise ValueError(f"indexed_sha must be a 40 or 64 character lower-case hex git id, got {self.indexed_sha!r}")


class IndexStateRepository:
    def __init__(self, db: Database):
        self._db = db

    def get(self, repo: str, branch: str) -> IndexState | None:
        with self._db.engine.connect() as c:
            r = c.execute(text("SELECT repo, branch, indexed_sha, model_id, updated_at FROM knowledge.index_state "
                               "WHERE repo = :r AND branch = :b"), {"r": repo, "b": branch}).mappings().first()
        return IndexState(**r) if r else None

    def set(self, state: IndexState) -> IndexState:
        """Insert or replace the state for (repo, branch). Returns it with the database's updated_at."""
        with self._db.engine.begin() as c:
            r = c.execute(text(
                "INSERT INTO knowledge.index_state(repo, branch, indexed_sha, model_id) VALUES (:r, :b, :s, :m) "
                "ON CONFLICT (repo, branch) DO UPDATE SET indexed_sha = EXCLUDED.indexed_sha, "
                "model_id = EXCLUDED.model_id, updated_at = clock_timestamp() "
                "RETURNING repo, branch, indexed_sha, model_id, updated_at"),
                {"r": state.repo, "b": state.branch, "s": state.indexed_sha, "m": state.model_id}).mappings().one()
        return IndexState(**r)

    def all(self) -> list[IndexState]:
        with self._db.engine.connect() as c:
            rs = c.execute(text("SELECT repo, branch, indexed_sha, model_id, updated_at FROM knowledge.index_state "
                                "ORDER BY repo, branch")).mappings().all()
        return [IndexState(**r) for r in rs]

    def delete(self, repo: str, branch: str) -> bool:
        with self._db.engine.begin() as c:
            n = c.execute(text("DELETE FROM knowledge.index_state WHERE repo = :r AND branch = :b"),
                          {"r": repo, "b": branch}).rowcount
        return n == 1
