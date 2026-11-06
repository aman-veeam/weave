"""Retention for the high-volume tables. The audit chain is never pruned: it is the record of truth."""
import time

from . import db
from .control import audit

DONE = ("merged", "approved", "rejected", "killed")


def prune(days: int) -> dict:
    cutoff = time.time() - days * 86400
    done = [r["id"] for r in db.rows(f"SELECT id FROM changes WHERE status IN ({','.join('?' * len(DONE))}) AND updated<?",
                                     (*DONE, cutoff))]
    out = {}
    with db.tx() as c:
        out["events"] = c.execute("DELETE FROM events WHERE ts<?", (cutoff,)).rowcount
        out["inbox"] = c.execute("DELETE FROM inbox WHERE created<? AND (acked IS NOT NULL OR delivered IS NULL)", (cutoff,)).rowcount
        out["traces"] = out["overlay_nodes"] = 0
        for cid in done:
            out["traces"] += c.execute("DELETE FROM traces WHERE change_id=?", (cid,)).rowcount
            out["overlay_nodes"] += c.execute("DELETE FROM nodes WHERE cell LIKE ?", (f"%@{cid}",)).rowcount
            c.execute("DELETE FROM edges WHERE cell LIKE ?", (f"%@{cid}",))
    audit.record("admin", "maintenance.prune", "", days=days, finished_changes=len(done), **out)
    return out
