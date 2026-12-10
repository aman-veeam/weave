"""One SQLite checkpointer for every graph thread: change threads (thread_id = change id) and agent threads.

Kept in its own file next to the control-plane database so graph state never mixes with the audit chain and
never holds its write lock. SqliteSaver serializes its own access, so one connection serves every thread.
"""
import sqlite3
import threading

from langgraph.checkpoint.sqlite import SqliteSaver

from .. import config

_saver: SqliteSaver | None = None
_lock = threading.Lock()


def saver() -> SqliteSaver:
    global _saver
    with _lock:
        if _saver is None:
            config.DATA.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(config.DATA / "checkpoints.db", check_same_thread=False, timeout=30)
            conn.execute("PRAGMA journal_mode=WAL")
            _saver = SqliteSaver(conn)
        return _saver
