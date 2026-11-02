"""Event bus and CDC stream (v1 stand-in for NATS JetStream).

Every audit event is also published here, so the bus is a change-data-capture log of everything every agent and
human did: agent.spawn/step/finish, tool.call, policy.deny, model.call, decision.*, kg.node.changed, gate.*,
change.status. Consumers read it by cursor (seq). Unlike the audit chain it is not tamper-evident and may be
pruned; the audit chain stays the record of truth.

In-process listeners (the Broadcast agent) are called synchronously after the event is stored.
"""
import json
import threading
import time
from typing import Callable

from .. import db

_listeners: list[tuple[str, Callable]] = []
_lock = threading.Lock()


def subscribe(topic_prefix: str, fn: Callable[[dict], None]):
    with _lock:
        _listeners.append((topic_prefix, fn))


def publish(topic: str, change_id: str = "", actor: str = "", /, **payload) -> int:
    payload_json = db.dumps(payload)
    with db.tx() as c:
        seq = c.execute("INSERT INTO events(ts,topic,change_id,actor,payload) VALUES(?,?,?,?,?)",
                        (time.time(), topic, change_id, actor, payload_json)).lastrowid
    ev = {"seq": seq, "topic": topic, "change_id": change_id, "actor": actor, "payload": payload}
    for prefix, fn in list(_listeners):
        if topic.startswith(prefix):
            fn(ev)
    return seq


def read(after: int = 0, topic_prefix: str = "", change_id: str = "", limit: int = 200) -> list[dict]:
    sql, args = "SELECT * FROM events WHERE seq>?", [after]
    if topic_prefix:
        sql += " AND topic LIKE ?"
        args.append(topic_prefix.replace("%", "") + "%")
    if change_id:
        sql += " AND change_id=?"
        args.append(change_id)
    rs = db.rows(sql + " ORDER BY seq LIMIT ?", (*args, max(1, min(limit, 1000))))
    for r in rs:
        r["payload"] = json.loads(r["payload"])
    return rs


def latest(limit: int = 60, topic_prefix: str = "") -> list[dict]:
    sql, args = "SELECT * FROM events", []
    if topic_prefix:
        sql += " WHERE topic LIKE ?"
        args.append(topic_prefix.replace("%", "") + "%")
    rs = db.rows(sql + " ORDER BY seq DESC LIMIT ?", (*args, limit))
    for r in rs:
        r["payload"] = json.loads(r["payload"])
    return rs
