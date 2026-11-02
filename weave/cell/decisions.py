"""Shared decision log per change: propose -> conflict check -> commit -> broadcast.

Conflict check (run by the Broadcast agent): deterministic rules first. Same type, overlapping scope, identical
text -> already committed; same author -> supersedes; different author -> the small-model judge decides whether it
really contradicts. A real conflict is rejected and goes to the decision owner (a human); agents never vote.
"""
import json
import time

from .. import db
from ..control import audit

TYPES = ("interface_contract", "implementation", "test_strategy")


def committed(change_id: str) -> list[dict]:
    rs = db.rows("SELECT * FROM decisions WHERE change_id=? AND status='committed' ORDER BY seq", (change_id,))
    for r in rs:
        r["scope"] = json.loads(r["scope"])
    return rs


def all_for(change_id: str) -> list[dict]:
    rs = db.rows("SELECT * FROM decisions WHERE change_id=? ORDER BY seq", (change_id,))
    for r in rs:
        r["scope"] = json.loads(r["scope"])
    return rs


def version(change_id: str) -> int:
    r = db.one("SELECT MAX(seq) v FROM decisions WHERE change_id=? AND status='committed'", (change_id,))
    return r["v"] or 0


def propose(change_id: str, dtype: str, scope, author: str, text: str) -> tuple[bool, str]:
    from . import broadcast
    if dtype not in TYPES:
        return False, f"type must be one of {', '.join(TYPES)}"
    scope = sorted({str(s).strip().lower() for s in (scope if isinstance(scope, list) else [scope]) if str(s).strip()})
    text = str(text or "").strip()[:2000]
    if not scope or not text:
        return False, "scope (list of symbol or file names) and text are required"
    supersedes, conflict, judged = None, None, ""
    for r in committed(change_id):  # rules first; no lock is held while the judge model runs
        if r["type"] != dtype or not set(r["scope"]) & set(scope):
            continue
        if r["text"] == text:
            return True, f"already committed as decision #{r['seq']}"
        if r["author"] == author:
            supersedes = r["seq"]
            continue
        clash, why = broadcast.judge(change_id, {"type": r["type"], "scope": r["scope"], "author": r["author"],
                                                 "text": r["text"]}, {"type": dtype, "scope": scope, "author": author,
                                                                      "text": text})
        if clash:
            conflict, judged = r, why
            break
        judged = f"judged compatible with #{r['seq']}: {why}"
    status = "rejected" if conflict else "committed"
    with db.tx() as c:
        seq = c.execute("INSERT INTO decisions(change_id,ts,type,scope,author,text,status,supersedes) VALUES(?,?,?,?,?,?,?,?)",
                        (change_id, time.time(), dtype, json.dumps(scope), author, text, status, supersedes)).lastrowid
        if supersedes and not conflict:
            c.execute("UPDATE decisions SET status='superseded' WHERE seq=?", (supersedes,))
    audit.record("broadcast", "decision." + status, change_id, seq=seq, type=dtype, scope=scope, author=author,
                 text=text, conflicts_with=conflict["seq"] if conflict else None, supersedes=supersedes, judge=judged)
    if conflict:
        return False, (f"REJECTED: conflicts with committed decision #{conflict['seq']} by {conflict['author']}: "
                       f"\"{conflict['text'][:300]}\" ({judged}). Follow the committed decision; a human resolves it.")
    return True, f"committed as decision #{seq} (log version {seq})"


def render(change_id: str) -> str:
    ds = committed(change_id)
    if not ds:
        return "(no committed decisions yet)"
    return "\n".join(f"#{d['seq']} [{d['type']}] scope={','.join(d['scope'])} by {d['author']}: {d['text']}" for d in ds)
