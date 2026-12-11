"""Semantic cache for single-shot gateway calls: a repeated or near-identical prompt gets the stored reply and no model call.

Scope is deliberately small. Only the agents listed in policy.toml [gateway.cache] are cached (the Spec Analyst
extraction and the Broadcast conflict judge), and only calls that are one user turn. A step inside an agent tool
loop depends on the files, tool results and decisions before it, so it is never cached.

A stored reply answers a call only when ALL of these hold:
  - same agent, same routed model and same system prompt (sha256), so a changed prompt or tier never reuses a reply;
  - the redacted user message is identical (sha256, no embedding needed), or its embedding is at least `threshold`
    cosine-similar to a stored one AND both contain exactly the same numbers and code identifiers. Embeddings treat
    "timeout 30s" and "timeout 60s" as near-identical; the identifier check is what stops them sharing a reply.
Entries expire after `ttl_days` and the table is capped at `max_entries` (least recently used go first).

The cache fails open. Postgres or the models being down, WEAVE_RAG=0 or a bad setting means no caching and the call
goes to the model as before; the first failure is audited as cache.unavailable, then not again for config.RAG_RETRY_S.
The kill switch and the budget run before the cache (gateway._admit), and a hit is traced and audited like any call,
with cost 0 and verdicts cache_hit {similarity, source_trace}.
"""
import hashlib
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import text

from .. import config
from . import audit, policy

MAX_EMBED_CHARS = 4000  # the identifier check still sees the whole message
NEAREST = 3             # near-hit candidates checked, best first


# ---- settings -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Settings:
    agents: frozenset
    threshold: float
    ttl_days: int
    max_entries: int


def settings() -> Settings:
    """policy.toml [gateway.cache]. An agent that holds tools runs a tool loop and may not be listed."""
    rules = policy.rules()
    c = rules.get("gateway", {}).get("cache", {})
    agents = frozenset(c.get("agents", []))
    for a in sorted(agents):
        if rules.get("agents", {}).get(a, {}).get("tools"):
            raise ValueError(f"agent {a!r} has tools (an agent tool loop); remove it from [gateway.cache].agents")
    s = Settings(agents, float(c.get("threshold", 0.95)), int(c.get("ttl_days", 14)), int(c.get("max_entries", 5000)))
    if not 0 < s.threshold <= 1 or s.ttl_days < 1 or s.max_entries < 1:
        raise ValueError("[gateway.cache] needs 0 < threshold <= 1, ttl_days >= 1 and max_entries >= 1")
    return s


# ---- what must match -----------------------------------------------------------------------------------------

NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
SNAKE = re.compile(r"\b[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+\b")
CAMEL = re.compile(r"\b[A-Za-z][a-z0-9]*(?:[A-Z][a-z0-9]*)+\b")  # restorePvc, RestoreJob, NATS
DOTTED = re.compile(r"\b\w+(?:[./]\w+)+\b")                       # api.py, src/restore/api.py, v1.2
QUOTED = re.compile(r"\"[^\"\n]{1,200}\"|`[^`\n]{1,200}`|(?<!\w)'[^'\n]{1,200}'(?!\w)")


def signature(text_: str) -> frozenset:
    """The numbers, code identifiers and quoted strings of a prompt. Two prompts may share a reply only if equal."""
    return frozenset(m.group(0) for rx in (NUMBER, SNAKE, CAMEL, DOTTED, QUOTED) for m in rx.finditer(text_))


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _vector(v: list[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in v) + "]"


# ---- storage ---------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Key:
    system_sha: str
    agent: str
    model: str
    prompt_sha: str


@dataclass(frozen=True)
class Entry:
    id: int
    prompt: str
    completion: str
    source_trace: str
    similarity: float


class PgStore:
    """knowledge.semantic_cache (migration 004). Every value is a bound parameter."""

    def __init__(self, db):
        self._db = db

    def exact(self, key: Key, ttl_days: int) -> Entry | None:
        with self._db.engine.connect() as c:
            r = c.execute(text("SELECT id, prompt, completion, source_trace FROM knowledge.semantic_cache "
                               "WHERE system_sha = :s AND agent = :a AND model = :m AND prompt_sha = :p "
                               "AND created > now() - make_interval(days => :d)"),
                          {"s": key.system_sha, "a": key.agent, "m": key.model, "p": key.prompt_sha, "d": ttl_days}).first()
        return Entry(r.id, r.prompt, r.completion, r.source_trace, 1.0) if r else None

    def nearest(self, key: Key, vector: list[float], ttl_days: int, limit: int) -> list[Entry]:
        with self._db.engine.begin() as c:
            # The key filters apply after the HNSW scan; iterative scan keeps scanning until enough rows pass them.
            c.exec_driver_sql("SET LOCAL hnsw.iterative_scan = strict_order")
            rs = c.execute(text(
                "SELECT id, prompt, completion, source_trace, 1 - (embedding <=> CAST(:q AS halfvec(1024))) AS sim "
                "FROM knowledge.semantic_cache WHERE system_sha = :s AND agent = :a AND model = :m "
                "AND created > now() - make_interval(days => :d) "
                "ORDER BY embedding <=> CAST(:q AS halfvec(1024)) LIMIT :n"),
                {"q": _vector(vector), "s": key.system_sha, "a": key.agent, "m": key.model, "d": ttl_days, "n": limit})
            return [Entry(r.id, r.prompt, r.completion, r.source_trace, float(r.sim)) for r in rs]

    def add(self, key: Key, prompt: str, vector: list[float], completion: str, source_trace: str,
            ttl_days: int, max_entries: int):
        with self._db.engine.begin() as c:
            c.execute(text(
                "INSERT INTO knowledge.semantic_cache(system_sha, agent, model, prompt_sha, prompt, embedding, "
                "completion, source_trace) VALUES (:s, :a, :m, :p, :prompt, CAST(:e AS halfvec(1024)), :c, :t) "
                "ON CONFLICT (system_sha, agent, model, prompt_sha) DO UPDATE SET prompt = EXCLUDED.prompt, "
                "embedding = EXCLUDED.embedding, completion = EXCLUDED.completion, "
                "source_trace = EXCLUDED.source_trace, created = now(), hits = 0, last_hit = NULL"),
                {"s": key.system_sha, "a": key.agent, "m": key.model, "p": key.prompt_sha, "prompt": prompt,
                 "e": _vector(vector), "c": completion, "t": source_trace})
            c.execute(text("DELETE FROM knowledge.semantic_cache WHERE created <= now() - make_interval(days => :d)"),
                      {"d": ttl_days})
            c.execute(text("DELETE FROM knowledge.semantic_cache WHERE id IN (SELECT id FROM knowledge.semantic_cache "
                           "ORDER BY coalesce(last_hit, created) DESC OFFSET :n)"), {"n": max_entries})

    def touch(self, entry_id: int):
        with self._db.engine.begin() as c:
            c.execute(text("UPDATE knowledge.semantic_cache SET hits = hits + 1, last_hit = now() WHERE id = :i"),
                      {"i": entry_id})

    def forget(self, key: Key):
        with self._db.engine.begin() as c:
            c.execute(text("DELETE FROM knowledge.semantic_cache WHERE system_sha = :s AND agent = :a "
                           "AND model = :m AND prompt_sha = :p"),
                      {"s": key.system_sha, "a": key.agent, "m": key.model, "p": key.prompt_sha})

    def clear(self) -> int:
        with self._db.engine.begin() as c:
            return c.execute(text("DELETE FROM knowledge.semantic_cache")).rowcount


# ---- the cache -------------------------------------------------------------------------------------------------

@dataclass
class Hit:
    completion: str
    similarity: float
    source_trace: str


@dataclass
class Ticket:
    """What lookup() learned: a hit, or what save() needs to store the reply of the call that follows the miss."""
    store: object
    key: Key
    prompt: str
    vector: list[float]
    settings: Settings
    hit: Hit | None = None


_last = threading.local()  # the entry the current thread's latest call() answered from or stored: reject_last() drops it


def _knowledge_backend():
    """(store, embed) over the shared knowledge service; None when RAG is off; raises when it is unreachable."""
    from ..rag.integration import knowledge  # heavy import, loaded on first use
    k = knowledge()
    if not k.enabled:
        return None
    svc = k.service
    if svc is None:
        raise RuntimeError("knowledge service is unavailable")
    return PgStore(svc.db), lambda t: svc.embedder.embed_texts([t])[0]


class SemanticCache:
    def __init__(self, backend: Callable | None = None):
        """backend() returns (store, embed(text) -> vector), None to skip silently, or raises when unavailable."""
        self._backend = backend or _knowledge_backend
        self._failed_at = 0.0

    def _fail(self, error: Exception):
        self._failed_at = time.time()
        audit.record("gateway", "cache.unavailable", "", error=str(error)[:300])

    def lookup(self, agent: str, model: str, system: str, messages: list[dict]) -> Ticket | None:
        """None: not cacheable here, or the cache is unavailable. Otherwise a Ticket; ticket.hit is set on a hit."""
        _last.key = None
        if time.time() - self._failed_at < config.RAG_RETRY_S:
            return None
        try:
            cfg = settings()
            if (agent not in cfg.agents or len(messages) != 1 or messages[0]["role"] != "user"
                    or not isinstance(messages[0]["content"], str)):
                return None
            backend = self._backend()
            if backend is None:
                return None
            store, embed = backend
            prompt = messages[0]["content"]
            key = Key(_sha(system), agent, model, _sha(prompt))
            exact = store.exact(key, cfg.ttl_days)
            if exact:
                return self._hit(Ticket(store, key, prompt, [], cfg), exact, 1.0)
            vector = embed(prompt[:MAX_EMBED_CHARS])
            ticket = Ticket(store, key, prompt, vector, cfg)
            wanted = signature(prompt)
            for near in store.nearest(key, vector, cfg.ttl_days, NEAREST):
                if near.similarity >= cfg.threshold and signature(near.prompt) == wanted:
                    return self._hit(ticket, near, near.similarity)
            return ticket
        except Exception as e:  # noqa: BLE001 - the cache never blocks a model call
            self._fail(e)
            return None

    def _hit(self, ticket: Ticket, entry: Entry, similarity: float) -> Ticket:
        ticket.store.touch(entry.id)
        ticket.hit = Hit(entry.completion, round(similarity, 4), entry.source_trace)
        _last.key = (ticket.store, ticket.key)
        return ticket

    def save(self, ticket: Ticket, completion: str, trace_id: str):
        try:
            ticket.store.add(ticket.key, ticket.prompt, ticket.vector, completion, trace_id,
                             ticket.settings.ttl_days, ticket.settings.max_entries)
            _last.key = (ticket.store, ticket.key)
        except Exception as e:  # noqa: BLE001
            self._fail(e)

    def reject_last(self):
        """The reply this thread's latest call got from the cache (or stored) failed the caller's own check:
        drop it so it is not served again."""
        last = getattr(_last, "key", None)
        _last.key = None
        if last:
            try:
                last[0].forget(last[1])
            except Exception as e:  # noqa: BLE001
                self._fail(e)


_cache: SemanticCache | None = None
_cache_lock = threading.Lock()


def cache() -> SemanticCache:
    global _cache
    with _cache_lock:
        if _cache is None:
            _cache = SemanticCache()
        return _cache


def set_cache(c: SemanticCache | None):
    """Replace the process-wide instance (tests; None resets to the default on next use)."""
    global _cache
    with _cache_lock:
        _cache = c


def lookup(agent: str, model: str, system: str, messages: list[dict]) -> Ticket | None:
    return cache().lookup(agent, model, system, messages)


def save(ticket: Ticket, completion: str, trace_id: str):
    cache().save(ticket, completion, trace_id)


def reject_last():
    cache().reject_last()


def clear() -> int:
    """`python -m weave cache-clear`: delete every entry. Needs Postgres, not the models."""
    from ..rag.database import Database
    from ..rag.migrations import Migrator
    from ..rag.settings import PostgresSettings
    db = Database(PostgresSettings.from_env())
    try:
        Migrator(db).migrate()
        return PgStore(db).clear()
    finally:
        db.dispose()
