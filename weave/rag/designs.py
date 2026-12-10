"""Approved design documents in the knowledge service, next to code: repo "design-docs", source "design".

Opt-in and side by side: weave/knowledge/index.py stays the design search agents use (search_designs). Indexing the
same documents here lets the two be compared on the same questions before anyone switches (RAG-PLAN.md section 8).
Same visibility rule as index.py: only the head (latest approved) commit of a non-quarantined document.
"""
from .files import SourceFile
from .ingestor import BranchReport

DESIGN_REPO = "design-docs"
DESIGN_BRANCH = "main"


def approved_documents() -> dict[str, tuple[str, SourceFile]]:
    """path -> (approved commit hash, Markdown file) for every searchable design document."""
    from ..knowledge import docmodel, store
    out = {}
    for doc in store.all_docs():
        head = store.head(doc["id"])
        if doc["quarantined"] or head is None:
            continue
        body = docmodel.to_markdown(head["model"]["blocks"]).strip()
        if not body:
            continue
        path = f"{doc['id']}.md"
        out[path] = (head["hash"], SourceFile(path, f"# {doc['title']}\n\n{body}\n", head["hash"], None, "design"))
    return out


def sync(ingestor) -> BranchReport:
    """Index every approved design document; drop the ones that were unapproved, quarantined or deleted."""
    return ingestor.sync_documents(DESIGN_REPO, DESIGN_BRANCH, approved_documents())
