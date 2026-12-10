"""Tamper-evident audit log. Every event carries the hash of the one before it (one global chain).

Two extra defences against someone who can write the database:
- each event also gets an HMAC of its hash, keyed by a secret kept OUTSIDE the data folder, so a rewritten
  chain with recomputed hashes no longer verifies;
- a head anchor (seq + hash of the newest event) is kept outside the data folder too, so deleting the newest
  events (truncation) is detected.
A process running as the same OS user can still read the key; production writes the chain to WORM storage.
Agents never get a handle on this module's write path through a tool: only the control plane calls record().
"""
import hashlib
import hmac
import json
import os
import secrets
import time

from .. import config, db
from . import bus


def _hash(prev, ts, actor, kind, change_id, data_json) -> str:
    return hashlib.sha256("\n".join([prev, f"{ts:.6f}", actor, kind, change_id, data_json]).encode()).hexdigest()


def _key() -> bytes:
    f = config.KEYS / "audit.key"
    if not f.exists():
        config.KEYS.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_bytes(secrets.token_bytes(32))
        try:
            os.link(tmp, f)  # atomic create-if-absent: two processes starting at once agree on one key
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    return f.read_bytes()


def _mac(h: str) -> str:
    return hmac.new(_key(), h.encode(), hashlib.sha256).hexdigest()


def _anchor_file():
    # One anchor per database, named by its path, so test and demo homes never clash.
    return config.KEYS / f"anchor-{hashlib.sha256(str(config.DB_FILE.resolve()).encode()).hexdigest()[:16]}.json"


def _write_anchor(seq: int, h: str):
    f = _anchor_file()
    tmp = f.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"seq": seq, "hash": h, "db": str(config.DB_FILE)}))
    # On Windows a rename onto a file that someone has open for a moment (verify() reading it, a virus scanner)
    # fails with PermissionError. Retry for up to ~2 s, then let the error through: the anchor must not go stale.
    for attempt in range(100):
        try:
            os.replace(tmp, f)
            return
        except PermissionError:
            if attempt == 99:
                raise
            time.sleep(0.02)


def record(actor: str, kind: str, change_id: str = "", /, **data) -> str:
    """Append one event. Called *before* the action it describes takes effect."""
    data_json = db.dumps(data)
    with db.tx() as c:
        last = c.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        prev = last["hash"] if last else ""
        ts = time.time()
        h = _hash(prev, ts, actor, kind, change_id, data_json)
        seq = c.execute("INSERT INTO audit(ts,prev_hash,hash,actor,kind,change_id,data,mac) VALUES(?,?,?,?,?,?,?,?)",
                        (ts, prev, h, actor, kind, change_id, data_json, _mac(h))).lastrowid
        _write_anchor(seq, h)  # inside the write lock, so the anchor always names the true head
    bus.publish(kind, change_id, actor, **data)  # CDC: every audited action is also on the event stream
    return h


def events(change_id: str | None = None, limit: int = 500):
    if change_id:
        rs = db.rows("SELECT * FROM audit WHERE change_id=? ORDER BY seq DESC LIMIT ?", (change_id, limit))
    else:
        rs = db.rows("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,))
    for r in rs:
        r["data"] = json.loads(r["data"])
    return rs


def verify() -> tuple[bool, int, str]:
    """Walk the whole chain. Returns (intact, events checked, reason when broken)."""
    prev, n, macs_started, head = "", 0, False, None
    for r in db.rows("SELECT * FROM audit ORDER BY seq"):
        if r["prev_hash"] != prev or _hash(prev, r["ts"], r["actor"], r["kind"], r["change_id"], r["data"]) != r["hash"]:
            return False, n, f"event #{r['seq']} does not match the chain"
        if r["mac"]:
            macs_started = True
            if not hmac.compare_digest(r["mac"], _mac(r["hash"])):
                return False, n, f"event #{r['seq']} has a bad HMAC (the chain was rewritten)"
        elif macs_started:
            return False, n, f"event #{r['seq']} has no HMAC (written without the key)"
        prev, n, head = r["hash"], n + 1, r
    f = _anchor_file()
    if not f.exists() and macs_started:
        return False, n, "the head anchor is missing (it is written with every signed event)"
    if f.exists():
        a = json.loads(f.read_text())
        if not head or head["seq"] < a["seq"]:
            return False, n, f"events after #{head['seq'] if head else 0} are missing (the anchor says #{a['seq']})"
        at = db.one("SELECT hash FROM audit WHERE seq=?", (a["seq"],))
        if not at or at["hash"] != a["hash"]:
            return False, n, f"event #{a['seq']} differs from the head anchor"
    return True, n, ""
