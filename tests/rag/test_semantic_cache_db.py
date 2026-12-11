"""Migration 004 and the semantic-cache table on real Postgres (a fresh database per test)."""
import hashlib
import json
import uuid

import pytest
from sqlalchemy import text

from weave import config, db
from weave.control import gateway, semantic_cache
from weave.control.semantic_cache import Key, PgStore, SemanticCache

from .fakes import bag_of_words

DIM = 1024


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def key(prompt="p", system="s", agent="spec_analyst", model="m") -> Key:
    return Key(sha(system), agent, model, sha(prompt))


def vec(t: str) -> list[float]:
    return bag_of_words(t, DIM)


@pytest.fixture
def store(migrated_db):
    return PgStore(migrated_db)


def rows(db_, sql, **kw):
    with db_.engine.connect() as c:
        return c.execute(text(sql), kw).all()


def test_migration_004_creates_the_table_and_a_cosine_hnsw_index(migrated_db):
    cols = {r.column_name: r.udt_name for r in rows(migrated_db, "SELECT column_name, udt_name FROM information_schema.columns "
                                                    "WHERE table_schema='knowledge' AND table_name='semantic_cache'")}
    assert cols == {"id": "int8", "system_sha": "text", "agent": "text", "model": "text", "prompt_sha": "text",
                    "prompt": "text", "embedding": "halfvec", "completion": "text", "source_trace": "text",
                    "created": "timestamptz", "hits": "int4", "last_hit": "timestamptz"}
    index = rows(migrated_db, "SELECT indexdef FROM pg_indexes WHERE indexname='semantic_cache_embedding_idx'")[0].indexdef
    assert "USING hnsw" in index and "halfvec_cosine_ops" in index


def test_exact_lookup_needs_the_whole_key(store):
    store.add(key("hello"), "hello", vec("hello"), "reply", "t1", 14, 100)
    assert store.exact(key("hello"), 14).completion == "reply"
    for other in (key("hello", system="x"), key("hello", agent="broadcast"), key("hello", model="n"), key("bye")):
        assert store.exact(other, 14) is None


def test_nearest_orders_by_cosine_similarity_and_filters_by_key(store):
    for p in ("restore the volume claim", "restore the volume", "warehouse load fails nightly"):
        store.add(key(p), p, vec(p), p.upper(), "t", 14, 100)
    store.add(key("restore the volume claim", system="other"), "x", vec("restore the volume claim"), "OTHER", "t", 14, 100)
    near = store.nearest(key("q"), vec("restore the volume claim"), 14, 3)
    assert [n.completion for n in near] == ["RESTORE THE VOLUME CLAIM", "RESTORE THE VOLUME", "WAREHOUSE LOAD FAILS NIGHTLY"]
    assert near[0].similarity == pytest.approx(1.0, abs=1e-3) and near[0].similarity > near[1].similarity > near[2].similarity
    assert store.nearest(key("q", agent="broadcast"), vec("restore"), 14, 3) == []


def test_ttl_hides_and_prunes_old_entries(store, migrated_db):
    store.add(key("old"), "old", vec("old"), "r", "t", 14, 100)
    with migrated_db.engine.begin() as c:
        c.execute(text("UPDATE knowledge.semantic_cache SET created = now() - interval '15 days'"))
    assert store.exact(key("old"), 14) is None and store.nearest(key("q"), vec("old"), 14, 3) == []
    store.add(key("new"), "new", vec("new"), "r", "t", 14, 100)  # an insert prunes the expired row
    assert [r.prompt for r in rows(migrated_db, "SELECT prompt FROM knowledge.semantic_cache")] == ["new"]


def test_max_entries_drops_the_least_recently_used(store, migrated_db):
    for p in ("a", "b", "c"):
        store.add(key(p), p, vec(p), p, "t", 14, 3)
    first = store.exact(key("a"), 14)
    store.touch(first.id)  # "a" is now the most recently used; "b" the least
    store.add(key("d"), "d", vec("d"), "d", "t", 14, 3)
    assert sorted(r.prompt for r in rows(migrated_db, "SELECT prompt FROM knowledge.semantic_cache")) == ["a", "c", "d"]


def test_hit_counters_and_upsert(store, migrated_db):
    store.add(key("p"), "p", vec("p"), "first", "t1", 14, 100)
    e = store.exact(key("p"), 14)
    store.touch(e.id)
    store.touch(e.id)
    r = rows(migrated_db, "SELECT hits, last_hit FROM knowledge.semantic_cache")[0]
    assert r.hits == 2 and r.last_hit is not None
    store.add(key("p"), "p", vec("p"), "second", "t2", 14, 100)  # same key: replaced, counters reset
    r = rows(migrated_db, "SELECT hits, last_hit, completion, source_trace FROM knowledge.semantic_cache")
    assert len(r) == 1 and (r[0].hits, r[0].last_hit, r[0].completion, r[0].source_trace) == (0, None, "second", "t2")


def test_hostile_text_is_data_not_sql(store, migrated_db):
    nasty = "x'); DROP TABLE knowledge.semantic_cache; --"
    store.add(key(nasty), nasty, vec(nasty), nasty, "t", 14, 100)
    assert store.exact(key(nasty), 14).completion == nasty
    assert store.nearest(key("q", system=nasty), vec(nasty), 14, 3) == []


def test_forget_and_clear(store):
    store.add(key("a"), "a", vec("a"), "r", "t", 14, 100)
    store.add(key("b"), "b", vec("b"), "r", "t", 14, 100)
    store.forget(key("a"))
    assert store.exact(key("a"), 14) is None and store.exact(key("b"), 14)
    assert store.clear() == 1 and store.clear() == 0


def test_a_check_constraint_rejects_a_bad_hash(migrated_db):
    with pytest.raises(Exception, match="system_sha"):
        with migrated_db.engine.begin() as c:
            c.execute(text("INSERT INTO knowledge.semantic_cache(system_sha, agent, model, prompt_sha, prompt, "
                           "embedding, completion, source_trace) VALUES ('nope', 'a', 'm', :p, 'x', "
                           "CAST(:e AS halfvec(1024)), 'c', 't')"), {"p": sha("x"), "e": semantic_cache._vector(vec("x"))})


def test_gateway_round_trip_through_postgres(store, monkeypatch):
    semantic_cache.set_cache(SemanticCache(lambda: (store, vec)))
    calls = []
    cid = "c-" + uuid.uuid4().hex[:8]  # background threads of earlier tests may call the gateway too: count only ours
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND,
                        lambda m, s, msgs: (calls.append(1) or json.dumps({"n": len(calls)}), 10, 5, 0.01)
                        if cid in s else ("{}", 1, 1, 0.0))
    spec = "Add a retry to the restore job when the volume is busy and log every attempt"
    try:
        first = gateway.call(cid, "spec_analyst", f"sys {cid}", [{"role": "user", "content": spec}])
        assert gateway.call(cid, "spec_analyst", f"sys {cid}", [{"role": "user", "content": spec}]) == first
        assert gateway.call(cid, "spec_analyst", f"sys {cid}", [{"role": "user", "content": spec.replace("Add a", "Add")}]) == first
        slower = spec.replace("busy", "busy for 30 seconds")
        assert gateway.call(cid, "spec_analyst", f"sys {cid}", [{"role": "user", "content": slower}]) != first
    finally:
        semantic_cache.set_cache(None)
    assert len(calls) == 2
    assert [r.hits for r in rows(store._db, "SELECT hits FROM knowledge.semantic_cache ORDER BY id")] == [2, 0]


def test_cache_clear_command(fresh_db):
    import os
    import subprocess
    import sys
    from pathlib import Path
    s = fresh_db.settings
    env = {**os.environ, "WEAVE_PG_DATABASE": s.database, "WEAVE_PG_PASSWORD_FILE": str(s.password_file),
           "WEAVE_PG_HOST": s.host, "WEAVE_PG_PORT": str(s.port)}

    def run():
        r = subprocess.run([sys.executable, "-m", "weave", "cache-clear"], cwd=Path(__file__).resolve().parents[2], env=env,
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        return r.stdout

    assert "Cleared 0 semantic-cache entries" in run()  # on an empty database it also applies the migrations
    PgStore(fresh_db).add(key("a"), "a", vec("a"), "r", "t", 14, 100)
    assert "Cleared 1 semantic-cache entries" in run()
