"""Actions shared by the web page and the CLI. Each one changes the store, then refreshes the index."""
import getpass

from ..control import audit
from . import checks, docmodel, parse, store


def _reindex(doc_id: str):
    from . import index  # LlamaIndex takes seconds to import; load it only when a doc actually changes
    index.reindex_doc(doc_id)


class ActionError(Exception):
    """Safe-to-show message."""


def author() -> str:
    return getpass.getuser()


def upload(title: str, message: str, filename: str, data: bytes):
    title, message = title.strip(), message.strip()
    if not title or len(title) > 120:
        raise ActionError("Title is required (max 120 characters)")
    if not message or len(message) > 300:
        raise ActionError("Commit message is required (max 300 characters)")
    try:
        doc_id = store.slugify(title)
    except ValueError as e:
        raise ActionError(str(e))
    blocks, pflags = parse.parse(filename, data)
    if not any(b["x"].strip() for b in blocks):
        raise parse.Rejected("Document has no readable text")
    secs = docmodel.sections(blocks)
    prev = store.head(doc_id)
    old = docmodel.sections(prev["model"]["blocks"]) if prev else []
    stats = docmodel.diff(old, secs)
    flags = pflags + checks.scan(secs, old, stats)
    audit.record(author(), "kb.upload", "", title=title, filename=filename[:200], flags=flags)
    doc_id, h, review = store.add_commit(
        title, author(), message, "upload", filename, store.save_blob(data), {"blocks": blocks},
        docmodel.summarize(secs, stats, bool(prev)), stats, flags)
    _reindex(doc_id)
    return doc_id, h, review


def restore(doc_id: str, target_hash: str):
    """Like `git revert`: adds a new commit holding an older approved version."""
    target = store.get_commit(target_hash)
    if not target or target["doc_id"] != doc_id:
        raise ActionError("Commit not found for this document")
    if target["review"] != "approved":
        raise ActionError("Only approved versions can be restored")
    audit.record(author(), "kb.restore", "", doc=doc_id, commit=target_hash)
    cur = store.head(doc_id)
    old = docmodel.sections(cur["model"]["blocks"]) if cur else []
    new = docmodel.sections(target["model"]["blocks"])
    stats = docmodel.diff(old, new)
    doc = store.get_doc(doc_id)
    n = store.version_no(doc_id, target["seq"])
    store.add_commit(doc["title"], author(), f"Revert to v{n} ({target['hash'][:8]})", "revert", target["filename"],
                     target["content_hash"], target["model"], f"Restored v{n}. " + docmodel.summarize(new, stats, True),
                     stats, [])
    _reindex(doc_id)


def revert_last(doc_id: str):
    cur = store.head(doc_id)
    prev = store.prev_approved(doc_id, cur["seq"]) if cur else None
    if not prev:
        raise ActionError("There is no earlier approved version to go back to")
    restore(doc_id, prev["hash"])


def review(doc_id: str, h: str, approve: bool):
    c = store.get_commit(h)
    if not c or c["doc_id"] != doc_id or c["review"] != "needs_review":
        raise ActionError("This commit is not waiting for review")
    audit.record(author(), "kb.review", "", doc=doc_id, commit=h, verdict="approved" if approve else "rejected")
    store.set_review(h, "approved" if approve else "rejected")
    _reindex(doc_id)


def quarantine(doc_id: str, on: bool, reason: str = ""):
    if not store.get_doc(doc_id):
        raise ActionError("Unknown document")
    audit.record(author(), "kb.quarantine" if on else "kb.release", "", doc=doc_id, reason=reason.strip()[:200])
    store.set_quarantine(doc_id, on, reason.strip()[:200] or "Marked as suspicious")
    _reindex(doc_id)
