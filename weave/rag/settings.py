"""Settings for the knowledge service: where Postgres is, and how the vector table is shaped.

Both classes are frozen (read-only after creation). Use the `with_...` methods to get a changed copy.
Every value that ends up inside SQL text (names, configs) is validated here, once, so nothing unsafe can reach a
query later.
"""
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path

from sqlalchemy.engine import URL

from .. import config

IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")  # Postgres identifier we allow: lower case, max 63 chars


def check_identifier(value: str, what: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.match(value):
        raise ValueError(f"{what} must match {IDENTIFIER.pattern}, got {value!r}")
    return value


def default_password_file() -> Path:
    return config.DATA / "secrets" / "pg_password"


@dataclass(frozen=True)
class PostgresSettings:
    """How to reach the knowledge database. The password lives in a file, never in code or env values."""

    host: str = "127.0.0.1"
    port: int = 5432
    database: str = "weave_knowledge"
    user: str = "weave"
    password_file: Path = None  # None means default_password_file()
    connect_timeout_s: int = 5

    def __post_init__(self):
        if not isinstance(self.host, str) or not self.host.strip():
            raise ValueError("host must be a non-empty string")
        if not isinstance(self.port, int) or isinstance(self.port, bool) or not 1 <= self.port <= 65535:
            raise ValueError(f"port must be an integer from 1 to 65535, got {self.port!r}")
        check_identifier(self.database, "database")
        check_identifier(self.user, "user")
        if not isinstance(self.connect_timeout_s, int) or self.connect_timeout_s < 1:
            raise ValueError("connect_timeout_s must be a positive integer")
        object.__setattr__(self, "password_file", Path(self.password_file or default_password_file()))

    @classmethod
    def from_env(cls) -> "PostgresSettings":
        """Read WEAVE_PG_HOST, WEAVE_PG_PORT, WEAVE_PG_DATABASE, WEAVE_PG_USER, WEAVE_PG_PASSWORD_FILE."""
        env = os.environ
        port = env.get("WEAVE_PG_PORT", "5432")
        if not port.isdigit():
            raise ValueError(f"WEAVE_PG_PORT must be a number, got {port!r}")
        return cls(host=env.get("WEAVE_PG_HOST", "127.0.0.1"), port=int(port),
                   database=env.get("WEAVE_PG_DATABASE", "weave_knowledge"), user=env.get("WEAVE_PG_USER", "weave"),
                   password_file=env.get("WEAVE_PG_PASSWORD_FILE") or None)

    def with_database(self, database: str) -> "PostgresSettings":
        return replace(self, database=database)

    @property
    def password(self) -> str:
        if not self.password_file.is_file():
            raise FileNotFoundError(f"Postgres password file not found: {self.password_file} "
                                    "(run `python -m weave rag-secret`)")
        value = self.password_file.read_text(encoding="utf-8").strip()
        if not value:
            raise ValueError(f"Postgres password file is empty: {self.password_file}")
        return value

    @property
    def sync_url(self) -> URL:
        """URL for normal (blocking) connections, psycopg2 driver. URL.create escapes special characters."""
        return URL.create("postgresql+psycopg2", self.user, self.password, self.host, self.port, self.database)

    @property
    def async_url(self) -> URL:
        """URL for async connections, asyncpg driver (PGVectorStore needs both)."""
        return URL.create("postgresql+asyncpg", self.user, self.password, self.host, self.port, self.database)


TEXT_SEARCH_CONFIGS = ("simple", "english")


@dataclass(frozen=True)
class VectorTableSettings:
    """Shape of one LlamaIndex PGVectorStore table. LlamaIndex names the real table `data_<table_name>`."""

    table_name: str = "code_chunks"
    schema_name: str = "knowledge"
    embed_dim: int = 1024             # Qwen3-Embedding-0.6B output size (D2)
    text_search_config: str = "simple"  # keeps identifiers as written; "english" would stem them (D7)
    use_halfvec: bool = True          # 2 bytes per dimension instead of 4
    hnsw_m: int = 16
    hnsw_ef_construction: int = 64
    hnsw_ef_search: int = 40

    def __post_init__(self):
        check_identifier(self.table_name, "table_name")
        check_identifier(self.schema_name, "schema_name")
        if self.text_search_config not in TEXT_SEARCH_CONFIGS:
            raise ValueError(f"text_search_config must be one of {TEXT_SEARCH_CONFIGS}")
        limit = 4000 if self.use_halfvec else 2000  # pgvector's HNSW limit per type
        if not isinstance(self.embed_dim, int) or not 1 <= self.embed_dim <= limit:
            raise ValueError(f"embed_dim must be 1..{limit} for this vector type, got {self.embed_dim!r}")
        for name in ("hnsw_m", "hnsw_ef_construction", "hnsw_ef_search"):
            v = getattr(self, name)
            if not isinstance(v, int) or v < 1:
                raise ValueError(f"{name} must be a positive integer")

    def with_table(self, table_name: str) -> "VectorTableSettings":
        return replace(self, table_name=table_name)

    @property
    def physical_table_name(self) -> str:
        return f"data_{self.table_name}"

    @property
    def qualified_table_name(self) -> str:
        return f"{self.schema_name}.{self.physical_table_name}"

    @property
    def embedding_index_name(self) -> str:
        return f"{self.physical_table_name}_embedding_idx"  # the name PGVectorStore gives its HNSW index

    @property
    def hnsw_dist_method(self) -> str:
        # Must be a COSINE operator class: PGVectorStore orders results by cosine distance. Its own default for
        # halfvec is halfvec_l2_ops, which that query cannot use (see tests/rag/test_vector_table.py).
        return "halfvec_cosine_ops" if self.use_halfvec else "vector_cosine_ops"

    @property
    def hnsw_kwargs(self) -> dict:
        """A NEW dict on every call: PGVectorStore pops keys out of the dict it is given."""
        return {"hnsw_m": self.hnsw_m, "hnsw_ef_construction": self.hnsw_ef_construction,
                "hnsw_ef_search": self.hnsw_ef_search, "hnsw_dist_method": self.hnsw_dist_method}
