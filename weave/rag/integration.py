"""WEAVE <-> knowledge service: where the RAG pipeline plugs into the orchestration cell.

  - Context step (every agent step): retrieved, cited passages for the agent's task, plus a search_knowledge tool.
  - Grounding (intake): related code and docs attached to the CIS, shown at G1.
  - Merge re-index: the cell's base branch is indexed from the cell's own clone, the code agents build on, so the
    vector index follows main exactly like the code graph does.

Every search is scoped to a cell (its repo, base branch by default), audited with the change id, and filtered
through WEAVE's path policy again. Fails soft: without Postgres or the models, agents run without retrieved
context and the search tool says so.
"""
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .. import config
from ..control import audit, policy
from .gitsource import GitRepo
from .ingestor import BranchReport
from .retriever import AccessContext, Hit

UNAVAILABLE = "(knowledge service unavailable; use read_file, search_code and find_symbol instead)"
NO_MATCH = "(no indexed passage matches; the repositories may not cover this, do not guess)"


def _default_service():
    from .cli import _publish_change
    from .service import KnowledgeService
    from .settings import PostgresSettings
    # No reranker for agents: ~23 s per query on CPU. Fusion alone finds the right file in the top 5 ~80% of the time.
    return KnowledgeService(PostgresSettings.from_env(), use_reranker=False, on_change=_publish_change,
                            audit=audit.record)


class WeaveKnowledge:
    """One per process: the shared KnowledgeService (models load once) seen through a cell."""

    def __init__(self, factory: Callable | None = None, enabled: bool | None = None):
        self._factory = factory or _default_service
        self._enabled = config.RAG_ENABLED if enabled is None else enabled
        self._svc = None
        self._failed_at = 0.0
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def service(self):
        """The KnowledgeService, or None if disabled or unreachable (retried after config.RAG_RETRY_S)."""
        if not self._enabled:
            return None
        with self._lock:
            if self._svc is None:
                if self._failed_at and time.time() - self._failed_at < config.RAG_RETRY_S:
                    return None
                try:
                    svc = self._factory()
                    _ = svc.table  # connect, migrate and check the vector table now, not mid-task
                    self._svc = svc
                except Exception as e:  # noqa: BLE001 - any failure means "unavailable", never a crash
                    self._failed_at = time.time()
                    audit.record("knowledge_service", "rag.unavailable", "", error=str(e)[:300])
                    return None
            return self._svc

    # ---- retrieval ------------------------------------------------------------------------------------------

    @staticmethod
    def scope(cell: dict, repo: str = "", branch: str = "") -> tuple[list[str], list[str]]:
        """Own repo -> its base branch; another repo -> its main, unless a branch is named."""
        repo = repo or cell["id"]
        own = repo == cell["id"]
        return [repo], [branch or (cell.get("base_branch", "main") if own else "main")]

    def search(self, cell: dict, query: str, caller: str, change_id: str = "", repo: str = "", branch: str = "",
               k: int = 5, purpose: str = "") -> list[Hit] | None:
        """None when the service is unavailable. Raises ValueError for a bad query or filter."""
        svc = self.service
        if svc is None:
            return None
        repos, branches = self.scope(cell, repo, branch)
        hits = svc.search(query, AccessContext(caller, change_id=change_id, purpose=purpose), repos=repos,
                          branches=branches, k=k)
        return [h for h in hits if not policy.hidden(h.path)]  # the index skips these already; never trust one layer

    def context(self, cell: dict, query: str, caller: str, change_id: str = "",
                budget_tokens: int = config.RAG_CONTEXT_TOKENS, k: int = 5) -> str:
        """The Context step: a cited, untrusted-data block for the agent's first prompt, or '' if nothing helps."""
        try:
            hits = self.search(cell, query.strip()[:2000], caller, change_id, k=k, purpose="context")
        except Exception as e:  # noqa: BLE001 - retrieval must never stop an agent
            audit.record("knowledge_service", "rag.context_failed", change_id, caller=caller, error=str(e)[:300])
            return ""
        if not hits:
            return ""
        return self._pack(hits, budget_tokens, caller, change_id, "context")

    def tool(self, cell: dict, args: dict, caller: str, change_id: str = "") -> str:
        """search_knowledge(query, repo="", branch="") for agents."""
        try:
            hits = self.search(cell, str(args.get("query", "")), caller, change_id,
                               str(args.get("repo") or ""), str(args.get("branch") or ""), purpose="tool")
        except ValueError as e:
            return f"(invalid search: {e})"
        if hits is None:
            return UNAVAILABLE
        if not hits:
            return NO_MATCH
        return self._pack(hits, 2 * config.RAG_CONTEXT_TOKENS, caller, change_id, "tool")

    def _pack(self, hits: list[Hit], budget_tokens: int, caller: str, change_id: str, purpose: str) -> str:
        """Pack hits for a model and record exactly which passages it was given (rag.search lists what was found)."""
        packed = self._svc.context(hits, budget_tokens)
        audit.record(caller, "rag.packed", change_id, purpose=purpose, given=[h.citation for h in packed.used],
                     dropped=packed.dropped, tokens=packed.tokens, budget=budget_tokens)
        return packed.text

    def grounding(self, cell: dict, cis: dict, change_id: str = "", k: int = 3) -> list[dict]:
        """Related code/doc passages for the CIS (intake Grounding). Empty if nothing or unavailable."""
        query = f"{cis.get('feature', '')} " + " ".join(str(r.get("text", "")) for r in cis.get("requirements", [])[:3])
        try:
            hits = self.search(cell, query.strip()[:2000], "spec_analyst", change_id, k=k, purpose="grounding") or []
        except Exception as e:  # noqa: BLE001 - grounding is optional
            audit.record("knowledge_service", "rag.context_failed", change_id, caller="spec_analyst", error=str(e)[:300])
            return []
        return [{"citation": h.citation, "path": h.path, "text": h.text[:600]} for h in hits]

    # ---- keeping the index on main --------------------------------------------------------------------------

    def sync_cell(self, cell: dict) -> BranchReport | None:
        """Index the cell's base branch from the cell's clone (incremental; no-op when unchanged)."""
        svc = self.service
        repo = Path(cell["repo"])
        if svc is None or not (repo / ".git").exists():
            return None
        base = cell.get("base_branch", "main")
        git = GitRepo(cell["id"], repo)
        sha = git.run("rev-parse", "--verify", f"refs/heads/{base}^{{commit}}").decode().strip()
        with self._sync_lock:
            report = svc.ingestor.ingest_branch(cell["id"], base, sha, git)
        if report.mode != "unchanged":
            audit.record("knowledge_ingestor", "rag.reindexed", "", cell=cell["id"], branch=base, sha=sha,
                         mode=report.mode, files=report.files_indexed, deleted=report.files_deleted)
        return report

    def sync_cell_async(self, cell: dict):
        """After a merge: re-index in the background so the G3 request does not wait for embeddings."""
        def run():
            try:
                self.sync_cell(cell)
            except Exception as e:  # noqa: BLE001 - reported in the audit log, the merge already happened
                audit.record("knowledge_ingestor", "rag.reindex_failed", "", cell=cell["id"], error=str(e)[:300])
        threading.Thread(target=run, name=f"weave-rag-sync-{cell['id']}", daemon=True).start()


_knowledge: WeaveKnowledge | None = None
_knowledge_lock = threading.Lock()


def knowledge() -> WeaveKnowledge:
    global _knowledge
    with _knowledge_lock:
        if _knowledge is None:
            _knowledge = WeaveKnowledge()
        return _knowledge


def set_knowledge(k: WeaveKnowledge | None):
    """Replace the process-wide instance (tests; None resets to the default on next use)."""
    global _knowledge
    with _knowledge_lock:
        _knowledge = k
