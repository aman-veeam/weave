"""Command-line actions for the knowledge database: rag-secret, rag-migrate, rag-status, rag-backfill-identifiers."""
from pathlib import Path

from .database import Database, new_password
from .index_state import IndexStateRepository
from .migrations import Migrator
from .settings import PostgresSettings


def write_secret(path: Path) -> bool:
    """Create the password file if it does not exist. Never overwrites. Returns True when a file was created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8", newline="\n") as f:  # "x": fails if the file already exists
            f.write(new_password())
    except FileExistsError:
        return False
    return True


def secret(settings: PostgresSettings) -> str:
    created = write_secret(settings.password_file)
    return (f"Created password file {settings.password_file}" if created
            else f"Password file already exists, left unchanged: {settings.password_file}")


def migrate(settings: PostgresSettings) -> str:
    db = Database(settings)
    try:
        if not db.ping():
            return f"Cannot reach Postgres at {settings.host}:{settings.port} (is `docker compose up -d` running?)"
        applied = Migrator(db).migrate()
        return f"Applied migrations: {applied}" if applied else "Database is up to date."
    finally:
        db.dispose()


def backfill_identifiers(settings: PostgresSettings) -> str:
    """Split-identifier keywords for chunks indexed before migration 003. Needs no models; safe to run again."""
    from .service import KnowledgeService
    svc = KnowledgeService(settings, use_reranker=False)
    try:
        filled = svc.table.backfill_identifiers()
        return f"Filled identifier keywords for {filled} chunks."
    finally:
        svc.close()


def fetch_models() -> str:
    from .models import EMBEDDER, RERANKER
    lines = []
    for m in (EMBEDDER, RERANKER):
        if m.is_downloaded():
            lines.append(f"{m.model_id}: already in {m.local_dir}")
        else:
            lines.append(f"{m.model_id}: downloaded to {m.download()}")
    return "\n".join(lines)


def _publish_change(repo: str, branch: str, commit: str, files: list[str]):
    from ..control import bus
    bus.publish("rag.index.changed", "", "knowledge_ingestor", source="rag", repo=repo, branch=branch, sha=commit,
                files=files[:500])


def ingest(settings: PostgresSettings, repos: list[str] | None = None, fetch: bool = True) -> str:
    from ..cell import cells
    from .integration import WeaveKnowledge
    from .service import KnowledgeService
    from .sources import load_sources
    svc = KnowledgeService(settings, use_reranker=False, on_change=_publish_change)
    try:
        # A WEAVE cell's clone owns its base branch (it holds the local merges agents build on); GitHub owns the rest.
        owned = [c for c in cells.all_cells().values() if (c["repo"] / ".git").exists() and (not repos or c["id"] in repos)]
        reports = svc.ingest(load_sources(), only=repos, fetch=fetch,
                             skip={c["id"]: {c.get("base_branch", "main")} for c in owned})
        local = WeaveKnowledge(factory=lambda: svc, enabled=True)
        reports += [r for r in (local.sync_cell(c) for c in owned) if r]
        skipped = sorted({(p, why) for r in reports for p, why in r.skipped.items() if p != "*"})
        lines = [r.summary() for r in reports]
        if skipped:
            lines.append(f"Skipped files ({len(skipped)} distinct):")
            lines += [f"  {p}: {why}" for p, why in skipped]
        return "\n".join(lines) or "No repositories matched."
    finally:
        svc.close()


def sync_designs(settings: PostgresSettings) -> str:
    from . import designs
    from .service import KnowledgeService
    svc = KnowledgeService(settings, use_reranker=False)
    try:
        return designs.sync(svc.ingestor).summary()
    finally:
        svc.close()


def search(settings: PostgresSettings, query: str, repos=None, branches=None, source=None, k: int = 5,
           rerank: bool = True, show_context: bool = False) -> str:
    from ..control import audit
    from .retriever import AccessContext
    from .service import KnowledgeService
    svc = KnowledgeService(settings, use_reranker=rerank, audit=audit.record)
    try:
        hits = svc.search(query, AccessContext(caller="cli", purpose="cli"), repos=repos, branches=branches, source=source, k=k)
        if not hits:
            return "No matching passages."
        if show_context:
            return svc.context(hits).text
        out = []
        for i, h in enumerate(hits, 1):
            first = next((ln for ln in h.text.splitlines() if ln.strip()), "")[:100]
            out.append(f"{i}. [{h.score:.3f}] {h.citation}\n     {first}")
        return "\n".join(out)
    finally:
        svc.close()


def evaluate_index(settings: PostgresSettings, golden: Path, rerank: bool = True) -> str:
    from .evaluation import evaluate, load_golden
    from .retriever import RetrievalSettings
    from .service import KnowledgeService
    svc = KnowledgeService(settings, retrieval=RetrievalSettings(fused_top_k=20, final_k=10), use_reranker=rerank)
    try:
        res = evaluate(svc.retriever, load_golden(golden), "rerank" if rerank else "no-rerank")
        return res.summary() + ("\nNot in top 5: " + "; ".join(res.misses) if res.misses else "")
    finally:
        svc.close()


def status(settings: PostgresSettings) -> str:
    from .settings import VectorTableSettings
    from .vector_table import VectorTable
    db = Database(settings)
    try:
        if not db.ping():
            return f"Postgres at {settings.host}:{settings.port}: NOT reachable"
        m = Migrator(db)
        lines = [f"Postgres at {settings.host}:{settings.port}/{settings.database}: reachable, version {db.server_version()}",
                 f"pgvector: {db.extension_version('vector') or 'not installed'}, "
                 f"pg_trgm: {db.extension_version('pg_trgm') or 'not installed'}",
                 f"Migrations applied: {sorted(m.applied())} of {[x.version for x in m.available()]}"]
        if db.extension_version("vector"):
            states = IndexStateRepository(db).all()
            lines.append(f"Indexed repos: {len(states)}")
            table = VectorTable(db, VectorTableSettings())
            if 3 in m.applied() and table.exists() and (missing := table.missing_identifiers()):
                lines.append(f"Chunks without identifier keywords: {missing} "
                             "(run `python -m weave rag-backfill-identifiers`)")
            lines += [f"  {s.repo}@{s.branch}: {s.indexed_sha[:12]} ({s.model_id})" for s in states]
        return "\n".join(lines)
    finally:
        db.dispose()
