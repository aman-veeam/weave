"""Search index built on LlamaIndex. Local only: no LLM, no API keys, no network.

Pipeline: per-section chunks (LlamaIndex SentenceSplitter) ->vector search + BM25 keyword search -> reciprocal-rank fusion -> cross-encoder re-rank.
Only the head (latest approved) commit of a non-quarantined doc is ever in the index.
"""
import re

from llama_index.core import Document, Settings, StorageContext, VectorStoreIndex, load_index_from_storage
from llama_index.core.llms import MockLLM
from llama_index.core.node_parser import SentenceSplitter
from llama_index.core.retrievers import QueryFusionRetriever
from llama_index.core.vector_stores import MetadataFilter, MetadataFilters
from llama_index.embeddings.fastembed import FastEmbedEmbedding
from llama_index.retrievers.bm25 import BM25Retriever

from .. import config
from . import docmodel, store

SLUG = re.compile(r"^[a-z0-9-]{1,80}$")
POOL = config.POOL
HIDDEN_KEYS = ["doc_id", "commit", "author", "version"]  # kept as metadata, not fed to the embedder

_ready = False
_reranker = None
_cache = {"stamp": None, "idx": None}


def make_splitter(size: int = config.CHUNK_TOKENS, overlap: int = config.CHUNK_OVERLAP) -> SentenceSplitter:
    # Our own sentence splitter: LlamaIndex's default loads nltk word lists, and nltk refuses the hardlinked
    # files that uv creates in the venv, which crashed any section longer than one chunk.
    return SentenceSplitter(chunk_size=size, chunk_overlap=overlap, include_prev_next_rel=False,
                            chunking_tokenizer_fn=lambda t: [s for s in re.split(r"(?<=[.!?])\s+", t) if s])


def _init():
    global _ready
    if not _ready:
        config.MODELS.mkdir(parents=True, exist_ok=True)
        Settings.llm = MockLLM()  # LlamaIndex defaults to OpenAI; make sure nothing can ever call out
        Settings.embed_model = FastEmbedEmbedding(model_name=config.EMBED_MODEL, cache_dir=str(config.MODELS))
        _ready = True


def _rerank_model():
    global _reranker
    if _reranker is None:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        _reranker = TextCrossEncoder(config.RERANK_MODEL, cache_dir=str(config.MODELS))
    return _reranker


def fetch_models():
    """The only place that is allowed to download anything. Run once at install time."""
    _init()
    Settings.embed_model.get_text_embedding("warm up")
    list(_rerank_model().rerank("warm up", ["warm up"]))


def _stamp():
    f = config.VECTORS / "docstore.json"
    return f.stat().st_mtime_ns if f.exists() else None


def _index() -> VectorStoreIndex:
    """Load the persisted index, reloading when another process (the web page) has changed it."""
    _init()
    stamp = _stamp()
    if _cache["idx"] is None or _cache["stamp"] != stamp:
        if stamp is None:
            idx = VectorStoreIndex([])
        else:
            idx = load_index_from_storage(StorageContext.from_defaults(persist_dir=str(config.VECTORS)))
        _cache.update(idx=idx, stamp=stamp)
    return _cache["idx"]


def reindex_doc(doc_id: str) -> int:
    idx = _index()
    old = [i for i, n in idx.docstore.docs.items() if n.metadata.get("doc_id") == doc_id]
    if old:
        idx.delete_nodes(old, delete_from_docstore=True)
    doc, h = store.get_doc(doc_id), store.head(doc_id)
    nodes = []
    if doc and not doc["quarantined"] and h:
        version = store.version_no(doc_id, h["seq"])
        srcs = [Document(text=sec["text"] or sec["title"], excluded_embed_metadata_keys=HIDDEN_KEYS,
                         excluded_llm_metadata_keys=HIDDEN_KEYS,
                         metadata={"doc_id": doc_id, "title": doc["title"], "section": sec["title"], "version": version,
                                   "commit": h["hash"], "author": h["author"]})
                for sec in docmodel.sections(h["model"]["blocks"])]
        nodes = make_splitter().get_nodes_from_documents(srcs)
        idx.insert_nodes(nodes)
    config.VECTORS.mkdir(parents=True, exist_ok=True)
    idx.storage_context.persist(persist_dir=str(config.VECTORS))
    _cache["stamp"] = _stamp()
    return len(nodes)


def search(query: str, k: int = 6, doc_id: str | None = None, trace: dict | None = None):
    """Hybrid search. trace, when given, gets the count at each stage, for the RAG page and the audit trail."""
    trace = {} if trace is None else trace
    trace.update(chunks=0, pool=POOL, fused=0, kept=0, returned=0)
    if _stamp() is None:  # nothing was ever indexed: answer without loading the embedding model
        return []
    idx = _index()
    trace["chunks"] = len(idx.docstore.docs)
    if not idx.docstore.docs or (doc_id and not SLUG.match(doc_id)):
        return []
    filters = MetadataFilters(filters=[MetadataFilter(key="doc_id", value=doc_id)]) if doc_id else None
    retrievers = [idx.as_retriever(similarity_top_k=POOL, filters=filters)]
    try:
        retrievers.append(BM25Retriever.from_defaults(docstore=idx.docstore, similarity_top_k=POOL, filters=filters))
    except Exception:
        pass  # BM25 cannot be built when nothing matches the filter; vector search still works
    fused = QueryFusionRetriever(retrievers, similarity_top_k=POOL, num_queries=1, mode="reciprocal_rerank",
                                 use_async=False, llm=MockLLM()).retrieve(query)
    trace["fused"] = len(fused)
    if not fused:
        return []
    texts = [f"{n.node.metadata['title']} > {n.node.metadata['section']}\n{n.node.get_content(metadata_mode='none')}"
             for n in fused]
    scores = list(_rerank_model().rerank(query, texts))
    ranked = [p for p in sorted(zip(scores, fused), key=lambda p: p[0], reverse=True) if p[0] >= config.MIN_SCORE]
    trace["kept"] = len(ranked)
    ranked = ranked[:max(1, min(k, 20))]
    trace["returned"] = len(ranked)
    return [{"doc_id": n.node.metadata["doc_id"], "title": n.node.metadata["title"], "section": n.node.metadata["section"],
             "version": n.node.metadata["version"], "commit": n.node.metadata["commit"],
             "author": n.node.metadata["author"], "text": n.node.get_content(metadata_mode="none"),
             "score": round(float(s), 4)} for s, n in ranked]
