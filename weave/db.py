"""SQLite for the control plane. One file, WAL mode, a fresh connection per call (safe across threads)."""
import json
import sqlite3
from contextlib import closing, contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, prev_hash TEXT NOT NULL, hash TEXT UNIQUE NOT NULL,
    actor TEXT NOT NULL, kind TEXT NOT NULL, change_id TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_change ON audit(change_id, seq);
CREATE TABLE IF NOT EXISTS traces(
    id TEXT PRIMARY KEY, ts REAL NOT NULL, change_id TEXT NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL,
    system TEXT NOT NULL, prompt TEXT NOT NULL, completion TEXT NOT NULL, tokens_in INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL, cost REAL NOT NULL, guardrails TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS changes(
    id TEXT PRIMARY KEY, title TEXT NOT NULL, cell TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL,
    updated REAL NOT NULL, sponsor TEXT NOT NULL, spec_name TEXT NOT NULL, spec_hash TEXT NOT NULL,
    spec_md TEXT NOT NULL, cis TEXT NOT NULL DEFAULT '{}', cis_hash TEXT NOT NULL DEFAULT '',
    plan TEXT NOT NULL DEFAULT '{}', risk TEXT NOT NULL DEFAULT '', ceiling INTEGER NOT NULL DEFAULT 0,
    budget REAL NOT NULL DEFAULT 0, spent REAL NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0,
    round INTEGER NOT NULL DEFAULT 0, branch TEXT NOT NULL DEFAULT '', worktree TEXT NOT NULL DEFAULT '',
    paused INTEGER NOT NULL DEFAULT 0, killed INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS ledger(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, change_id TEXT NOT NULL, ts REAL NOT NULL, agent TEXT NOT NULL,
    kind TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ledger_change ON ledger(change_id, seq);
CREATE TABLE IF NOT EXISTS decisions(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, change_id TEXT NOT NULL, ts REAL NOT NULL, type TEXT NOT NULL,
    scope TEXT NOT NULL, author TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL, supersedes INTEGER);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS nodes(
    cell TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, file TEXT NOT NULL,
    line INTEGER NOT NULL, sha TEXT NOT NULL, PRIMARY KEY(cell, id));
CREATE INDEX IF NOT EXISTS nodes_name ON nodes(cell, name);
CREATE TABLE IF NOT EXISTS edges(cell TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL, kind TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS edges_src ON edges(cell, src);
CREATE INDEX IF NOT EXISTS edges_dst ON edges(cell, dst);
CREATE TABLE IF NOT EXISTS runs(
    id TEXT PRIMARY KEY, change_id TEXT NOT NULL, cell TEXT NOT NULL, agent TEXT NOT NULL, task TEXT NOT NULL,
    tier TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', level INTEGER NOT NULL, status TEXT NOT NULL,
    started REAL NOT NULL, ended REAL, steps INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0, last_action TEXT NOT NULL DEFAULT '', subscriptions TEXT NOT NULL DEFAULT '[]',
    report TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS runs_change ON runs(change_id, started);
CREATE TABLE IF NOT EXISTS events(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, topic TEXT NOT NULL, change_id TEXT NOT NULL,
    actor TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_topic ON events(topic, seq);
CREATE TABLE IF NOT EXISTS inbox(
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, event_seq INTEGER NOT NULL, text TEXT NOT NULL,
    created REAL NOT NULL, delivered REAL, acked REAL);
CREATE INDEX IF NOT EXISTS inbox_run ON inbox(run_id, id);
"""
# Columns added after the first release; ALTER fails harmlessly when they already exist.
MIGRATIONS = ["ALTER TABLE traces ADD COLUMN run_id TEXT NOT NULL DEFAULT ''",
              "ALTER TABLE nodes ADD COLUMN sig TEXT NOT NULL DEFAULT ''",
              "ALTER TABLE audit ADD COLUMN mac TEXT NOT NULL DEFAULT ''",
              "ALTER TABLE changes ADD COLUMN pr_url TEXT NOT NULL DEFAULT ''",
              "ALTER TABLE changes ADD COLUMN pr_number INTEGER NOT NULL DEFAULT 0",
              "ALTER TABLE traces ADD COLUMN replay_of TEXT NOT NULL DEFAULT ''",
              # the PR watcher's state: everything it needs to survive a restart (see orchestrator.poll_pr)
              "ALTER TABLE changes ADD COLUMN pr_opened_at REAL NOT NULL DEFAULT 0",
              "ALTER TABLE changes ADD COLUMN pr_checked_at REAL NOT NULL DEFAULT 0",
              "ALTER TABLE changes ADD COLUMN pr_activity_at REAL NOT NULL DEFAULT 0",
              "ALTER TABLE changes ADD COLUMN pr_last_review_at TEXT NOT NULL DEFAULT ''",
              "ALTER TABLE changes ADD COLUMN pr_decision TEXT NOT NULL DEFAULT ''",
              "ALTER TABLE changes ADD COLUMN pr_reviewer TEXT NOT NULL DEFAULT ''",
              "ALTER TABLE changes ADD COLUMN pr_flags TEXT NOT NULL DEFAULT ''",
              # a human turned budget control off for this change: no spending limit (orchestrator.set_budget_control)
              "ALTER TABLE changes ADD COLUMN budget_off INTEGER NOT NULL DEFAULT 0",
              # the opt-in live-test lane: on/off and the runs a human wrote (orchestrator.set_live_lane)
              "ALTER TABLE changes ADD COLUMN live_lane INTEGER NOT NULL DEFAULT 0",
              "ALTER TABLE changes ADD COLUMN live_runs TEXT NOT NULL DEFAULT '[]'"]

_ready = False


def conn():
    global _ready
    config.DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(config.DB_FILE, isolation_level=None, timeout=30)
    c.row_factory = sqlite3.Row
    if not _ready:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        for m in MIGRATIONS:
            try:
                c.execute(m)
            except sqlite3.OperationalError:
                pass
        _ready = True
    return c


@contextmanager
def tx():
    """One write transaction. BEGIN IMMEDIATE so two threads never interleave a read-then-write."""
    with closing(conn()) as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise


def rows(sql, args=()):
    with closing(conn()) as c:
        return [dict(r) for r in c.execute(sql, args)]


def one(sql, args=()):
    r = rows(sql, args)
    return r[0] if r else None


def run(sql, args=()):
    with closing(conn()) as c:
        c.execute(sql, args)


def setting(key, default=""):
    r = one("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else default


def set_setting(key, value):
    run("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def dumps(v) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False, default=str)
