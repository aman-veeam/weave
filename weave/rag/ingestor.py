"""Ingestion: keep the vector table in step with every wanted branch of every source repository.

Per (repo, branch):
  1. compare the branch's commit with index_state: same commit and model -> nothing to do;
  2. first run or model change -> every file; otherwise -> only files git says changed since the indexed commit;
  3. filter files (policy, binary, size, UTF-8), chunk them, embed only chunk texts not already in the cache;
  4. per file: delete its old chunks, insert the new ones and their split identifiers; deleted files lose their chunks;
  5. record the new commit in index_state, then report the change (rag.index.changed on the WEAVE bus) through on_change.
A crash before step 5 is safe: the next run diffs from the same old commit and redoes the same files.
Branches that disappear from the remote (or stop matching the patterns) lose their chunks and state.
"""
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from llama_index.core.schema import (
    MetadataMode,
    NodeRelationship,
    RelatedNodeInfo,
    TextNode,
)

from .chunking import Chunker
from .embedding_cache import EmbeddingCache, content_hash
from .embeddings import Embedder
from .files import FileFilter, Skipped, SourceFile
from .filters import FilterBuilder, check_value
from .gitsource import GitRepo
from .index_state import IndexState, IndexStateRepository
from .sources import RepoSource
from .vector_table import VectorTable

EMBEDDED_METADATA = ("path", "symbol", "language")  # the only metadata the embedding model sees with the text
NODE_NAMESPACE = uuid.UUID("5b0c2f1e-8c1d-4f62-9a57-6f0e2b7d1a11")

OnChange = Callable[[str, str, str, list[str]], None]  # (repo, branch, commit, changed paths)


@dataclass
class BranchReport:
    repo: str
    branch: str
    commit: str
    mode: str                     # "unchanged" | "full" | "incremental" | "removed" | "skipped"
    previous_commit: str | None = None
    files_indexed: int = 0
    files_deleted: int = 0
    chunks_written: int = 0
    embeddings_computed: int = 0
    embeddings_reused: int = 0
    skipped: dict[str, str] = field(default_factory=dict)  # path -> reason

    def summary(self) -> str:
        if self.mode in ("unchanged", "removed", "skipped"):
            return f"{self.repo}@{self.branch}: {self.mode}" + (f" ({self.skipped.get('*')})" if self.mode == "skipped" else "")
        return (f"{self.repo}@{self.branch} {self.commit[:10]} ({self.mode}): {self.files_indexed} files, "
                f"{self.chunks_written} chunks, {self.files_deleted} deleted, embeddings {self.embeddings_computed} new / "
                f"{self.embeddings_reused} reused, {len(self.skipped)} skipped")


def ref_doc_id(repo: str, branch: str, path: str) -> str:
    return f"{repo}:{branch}:{path}"


class Ingestor:
    def __init__(self, table: VectorTable, embedder: Embedder, states: IndexStateRepository, cache: EmbeddingCache,
                 chunker: Chunker | None = None, file_filter: FileFilter | None = None,
                 on_change: OnChange | None = None):
        self._table = table
        self._embedder = embedder
        self._states = states
        self._cache = cache
        self._chunker = chunker or Chunker()
        self._filter = file_filter or FileFilter()
        self._on_change = on_change

    # ---- repositories and branches ----------------------------------------------------------------------------

    def sync_repo(self, source: RepoSource, git: GitRepo, fetch: bool = True, skip: set[str] = frozenset()
                  ) -> list[BranchReport]:
        """skip: branches another source owns (a WEAVE cell's clone owns its base branch). They are neither
        indexed nor removed here."""
        git.ensure_cloned()
        if fetch:
            git.fetch()
        remote = {b: sha for b, sha in git.branches().items() if source.wants(b) and b not in skip}
        reports = []
        for branch in sorted(remote):
            try:
                check_value(branch)
            except ValueError:
                reports.append(BranchReport(source.name, branch, remote[branch], "skipped",
                                            skipped={"*": "branch name has characters the index cannot filter on"}))
                continue
            reports.append(self.ingest_branch(source.name, branch, remote[branch], git))
        for state in self._states.all():
            if state.repo == source.name and state.branch not in remote and state.branch not in skip:
                self.remove_branch(source.name, state.branch)
                reports.append(BranchReport(source.name, state.branch, state.indexed_sha, "removed"))
        return reports

    # ---- documents that do not live in git (approved design docs) ---------------------------------------------

    def sync_documents(self, repo: str, branch: str, docs: dict[str, tuple[str, SourceFile]]) -> BranchReport:
        """Make (repo, branch) hold exactly these documents: path -> (version id, file). Every document is
        re-chunked, but unchanged text is never re-embedded (embedding cache); documents not given are removed."""
        report = BranchReport(repo, branch, "", "full")
        nodes_by_file = {path: self._nodes_for(repo, branch, version, f) for path, (version, f) in docs.items()}
        self._embed([n for nodes in nodes_by_file.values() for n in nodes], report)
        store = self._table.store
        for path in sorted(self._table.paths(repo, branch) - set(docs)):
            store.delete(ref_doc_id(repo, branch, path))
            report.files_deleted += 1
        for path, nodes in nodes_by_file.items():
            store.delete(ref_doc_id(repo, branch, path))
            if nodes:
                store.add(nodes)
                self._table.index_identifiers(nodes)
            report.files_indexed += 1
            report.chunks_written += len(nodes)
        return report

    def remove_branch(self, repo: str, branch: str):
        self._table.store.delete_nodes(filters=FilterBuilder().equals("repo", repo).equals("branch", branch).build())
        self._states.delete(repo, branch)

    def ingest_branch(self, repo: str, branch: str, commit: str, git: GitRepo) -> BranchReport:
        state = self._states.get(repo, branch)
        model_id = self._embedder.model_id
        if state and state.indexed_sha == commit and state.model_id == model_id:
            return BranchReport(repo, branch, commit, "unchanged", previous_commit=commit)
        gone = state is not None and not git.has_commit(state.indexed_sha)  # force-push, or a re-cloned repo
        if state is None or state.model_id != model_id or gone:
            report = BranchReport(repo, branch, commit, "full", previous_commit=state.indexed_sha if state else None)
            self._table.store.delete_nodes(filters=FilterBuilder().equals("repo", repo).equals("branch", branch).build())
            upserted, deleted = git.list_files(commit), []
        else:
            report = BranchReport(repo, branch, commit, "incremental", previous_commit=state.indexed_sha)
            changes = git.changes(state.indexed_sha, commit)
            upserted, deleted = list(changes.upserted), list(changes.deleted)

        files: list[SourceFile] = []
        for path, (blob_sha, data) in git.read_files(commit, upserted).items():
            accepted = self._filter.accept(path, blob_sha, data)
            if isinstance(accepted, Skipped):
                report.skipped[path] = accepted.reason
            else:
                files.append(accepted)

        nodes_by_file = {f.path: self._nodes_for(repo, branch, commit, f) for f in files}
        self._embed([n for nodes in nodes_by_file.values() for n in nodes], report)

        store = self._table.store
        for path in deleted:
            store.delete(ref_doc_id(repo, branch, path))
            report.files_deleted += 1
        for path in sorted(set(upserted) - set(nodes_by_file)):  # now skipped (e.g. became binary): drop old chunks
            store.delete(ref_doc_id(repo, branch, path))
        for path, nodes in nodes_by_file.items():
            store.delete(ref_doc_id(repo, branch, path))
            if nodes:
                store.add(nodes)
                self._table.index_identifiers(nodes)
            report.files_indexed += 1
            report.chunks_written += len(nodes)

        self._states.set(IndexState(repo, branch, commit, model_id))
        changed = sorted(set(nodes_by_file) | set(deleted))
        if self._on_change and changed:
            self._on_change(repo, branch, commit, changed)
        return report

    # ---- nodes and embeddings ---------------------------------------------------------------------------------

    def _nodes_for(self, repo: str, branch: str, commit: str, f: SourceFile) -> list[TextNode]:
        nodes = []
        for i, c in enumerate(self._chunker.chunk(f)):
            metadata = {"repo": repo, "branch": branch, "path": f.path, "language": f.language or "text",
                        "source": f.source, "kind": c.kind, "symbol": c.symbol or "", "start_line": c.start_line,
                        "end_line": c.end_line, "commit_sha": commit, "blob_sha": f.blob_sha, "access_class": "normal"}
            hidden = [k for k in metadata if k not in EMBEDDED_METADATA]
            node = TextNode(id_=str(uuid.uuid5(NODE_NAMESPACE, f"{repo}\0{branch}\0{f.path}\0{i}")), text=c.text,
                            metadata=metadata, excluded_embed_metadata_keys=hidden, excluded_llm_metadata_keys=hidden)
            node.relationships[NodeRelationship.SOURCE] = RelatedNodeInfo(node_id=ref_doc_id(repo, branch, f.path))
            nodes.append(node)
        return nodes

    def _embed(self, nodes: list[TextNode], report: BranchReport):
        if not nodes:
            return
        model_id = self._embedder.model_id
        texts = {n.node_id: n.get_content(metadata_mode=MetadataMode.EMBED) for n in nodes}
        hashes = {nid: content_hash(t) for nid, t in texts.items()}
        cached = self._cache.get_many(model_id, list(hashes.values()))
        todo: dict[str, str] = {}  # hash -> text, unique texts only
        for nid, h in hashes.items():
            if h not in cached:
                todo.setdefault(h, texts[nid])
        fresh = dict(zip(todo, self._embedder.embed_texts(list(todo.values())), strict=True))
        self._cache.put_many(model_id, fresh)
        vectors = {**cached, **fresh}
        for n in nodes:
            n.embedding = vectors[hashes[n.node_id]]
        report.embeddings_computed += len(fresh)
        report.embeddings_reused += len(nodes) - len(fresh)
