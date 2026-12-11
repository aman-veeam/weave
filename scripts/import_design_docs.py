"""Import each cell's docs/DESIGN.md into the design-doc store as an approved document.

Run after `python -m weave cells-clone`. The store keeps a hash-chained history, so re-running adds a new version only
when the file changed. A clean file is approved on upload, as on the Design docs page; a file the guardrails flag
(secrets, prompt injection, large deletions) waits for a human to approve it there.
    uv run python scripts/import_design_docs.py
"""
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from weave.cell import cells, workspace  # noqa: E402
from weave.knowledge import service, store  # noqa: E402

DOC = "docs/DESIGN.md"


def main() -> int:
    imported = 0
    for cid, cell in cells.all_cells().items():
        path = Path(cell["repo"]) / DOC
        if not path.is_file():
            print(f"{cid}: no {DOC}, skipped")
            continue
        data = path.read_bytes()
        sha = workspace.head_sha(Path(cell["repo"]))
        head = store.head(store.slugify(f"{cid} design"))
        if head and head["content_hash"] == hashlib.sha256(data).hexdigest():
            print(f"{cid}: {DOC} unchanged, kept version {head['hash'][:10]}")
            continue
        doc_id, h, review = service.upload(f"{cid} design", f"Imported {DOC} from {cell.get('url', cid)} @ {sha[:10]}",
                                           "DESIGN.md", data)
        note = " - FLAGGED: approve or reject it on the Design docs page" if review == "needs_review" else ""
        print(f"{cid}: imported {DOC} as '{doc_id}' ({h[:10]}){note}")
        imported += 1
    print(f"{imported} design doc(s) imported")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
