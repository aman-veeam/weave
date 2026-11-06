"""Git-style commit log for documents, kept in SQLite.

Every commit hashes its parent, so editing history later breaks the chain.
Nothing is ever deleted: rollback is a new "revert" commit.
"""
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing

from .. import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs(
    id TEXT PRIMARY KEY, title TEXT NOT NULL, created REAL NOT NULL,
    quarantined INTEGER NOT NULL DEFAULT 0, quarantine_reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS commits(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, hash TEXT UNIQUE NOT NULL,
    doc_id TEXT NOT NULL REFERENCES docs(id), parent_hash TEXT NOT NULL,
    author TEXT NOT NULL, message TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL,
    filename TEXT NOT NULL, content_hash TEXT NOT NULL, model TEXT NOT NULL,
    summary TEXT NOT NULL, stats TEXT NOT NULL, flags TEXT NOT NULL, review TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS commits_doc ON commits(doc_id, seq);
"""

HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _conn():
    config.KNOWLEDGE.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(config.KB_DB_FILE, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c


def slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:80]
    if not slug:
        raise ValueError("Title needs at least one letter or digit")
    return slug


def _commit_hash(parent, doc_id, author, ts, message, kind, content_hash, model_json) -> str:
    parts = [parent, doc_id, author, f"{ts:.6f}", message, kind, content_hash,
             hashlib.sha256(model_json.encode()).hexdigest()]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def save_blob(data: bytes) -> str:
    h = hashlib.sha256(data).hexdigest()
    config.BLOBS.mkdir(parents=True, exist_ok=True)
    p = config.BLOBS / h
    if not p.exists():
        p.write_bytes(data)
    return h


def _row(r):
    if r is None:
        return None
    d = dict(r)
    for k in ("model", "stats", "flags"):
        d[k] = json.loads(d[k])
    return d


def add_commit(title, author, message, kind, filename, content_hash, model, summary, stats, flags):
    doc_id = slugify(title)
    now = time.time()
    model_json = json.dumps(model, sort_keys=True, ensure_ascii=False)
    review = "needs_review" if flags else "approved"
    with closing(_conn()) as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            if not c.execute("SELECT 1 FROM docs WHERE id=?", (doc_id,)).fetchone():
                c.execute("INSERT INTO docs(id,title,created) VALUES(?,?,?)", (doc_id, title, now))
            last = c.execute("SELECT hash FROM commits WHERE doc_id=? ORDER BY seq DESC LIMIT 1", (doc_id,)).fetchone()
            parent = last["hash"] if last else ""
            h = _commit_hash(parent, doc_id, author, now, message, kind, content_hash, model_json)
            c.execute(
                "INSERT INTO commits(hash,doc_id,parent_hash,author,message,ts,kind,filename,content_hash,"
                "model,summary,stats,flags,review) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (h, doc_id, parent, author, message, now, kind, filename, content_hash, model_json, summary,
                 json.dumps(stats), json.dumps(flags), review))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
    return doc_id, h, review


def get_doc(doc_id):
    with closing(_conn()) as c:
        r = c.execute("SELECT * FROM docs WHERE id=?", (doc_id,)).fetchone()
    return dict(r) if r else None


def get_commit(h):
    with closing(_conn()) as c:
        return _row(c.execute("SELECT * FROM commits WHERE hash=?", (h,)).fetchone())


def commits(doc_id):
    with closing(_conn()) as c:
        return [_row(r) for r in c.execute("SELECT * FROM commits WHERE doc_id=? ORDER BY seq DESC", (doc_id,))]


def head(doc_id):
    """Latest approved commit. This is the only version that search can see."""
    with closing(_conn()) as c:
        return _row(c.execute(
            "SELECT * FROM commits WHERE doc_id=? AND review='approved' ORDER BY seq DESC LIMIT 1", (doc_id,)).fetchone())


def prev_approved(doc_id, before_seq):
    with closing(_conn()) as c:
        return _row(c.execute(
            "SELECT * FROM commits WHERE doc_id=? AND review='approved' AND seq<? ORDER BY seq DESC LIMIT 1",
            (doc_id, before_seq)).fetchone())


def prev_commit(doc_id, before_seq):
    with closing(_conn()) as c:
        return _row(c.execute(
            "SELECT * FROM commits WHERE doc_id=? AND seq<? ORDER BY seq DESC LIMIT 1", (doc_id, before_seq)).fetchone())


def version_no(doc_id, seq) -> int:
    with closing(_conn()) as c:
        return c.execute("SELECT COUNT(*) FROM commits WHERE doc_id=? AND seq<=?", (doc_id, seq)).fetchone()[0]


def set_review(h, review):
    with closing(_conn()) as c:
        c.execute("UPDATE commits SET review=? WHERE hash=?", (review, h))


def set_quarantine(doc_id, on: bool, reason=""):
    with closing(_conn()) as c:
        c.execute("UPDATE docs SET quarantined=?, quarantine_reason=? WHERE id=?", (int(on), reason if on else "", doc_id))


def all_docs():
    with closing(_conn()) as c:
        return [dict(r) for r in c.execute("SELECT * FROM docs ORDER BY title")]


def verify_chain(doc_id) -> bool:
    prev = ""
    for r in reversed(commits(doc_id)):
        model_json = json.dumps(r["model"], sort_keys=True, ensure_ascii=False)
        want = _commit_hash(prev, doc_id, r["author"], r["ts"], r["message"], r["kind"], r["content_hash"], model_json)
        blob = config.BLOBS / r["content_hash"]
        if r["parent_hash"] != prev or want != r["hash"]:
            return False
        if not blob.exists() or hashlib.sha256(blob.read_bytes()).hexdigest() != r["content_hash"]:
            return False
        prev = r["hash"]
    return True
