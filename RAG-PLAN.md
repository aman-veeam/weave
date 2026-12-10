# WEAVE Knowledge Service: RAG Pipeline Plan

Status: **plan, not built yet. Technology decisions D1–D8 are made (decision log, section 3).**
Scope: the "Knowledge Service · versioned by commit SHA" box of the WEAVE architecture diagram:
Ingestor → Chunk + embed → Vector DB → Retriever (RAG) → Knowledge MCP server, plus the `kg.node.changed` event.

---

## 1. The problem in one sentence

Agents and developers need to ask "where and how does our product do X?" and get back the right pieces of **code and
design docs**, with exact file and line citations, for the commit they are working on, without any code leaving our
network.

## 2. The shape of the solution

```
git merge / push                                  agent or developer question
      │                                                       │
      ▼                                                       ▼
 Ingestor ── which files changed since last SHA?         Retriever
      │                                                   ├─ embed the query (same model)
      ▼                                                   ├─ vector search (pgvector, HNSW)
 Chunker ── LlamaIndex CodeSplitter (tree-sitter)         ├─ keyword search (Postgres full-text)
      │                                                   ├─ fuse the two lists (RRF)
      ▼                                                   ├─ re-rank (Qwen3-Reranker-0.6B)
 Embedder ── Qwen3-Embedding-0.6B (local, LlamaIndex/HF) ├─ drop weak hits, apply access filter
      │                                                   └─ pack: merge neighbours, cite path:lines@sha
      ▼                                                               │
 PostgreSQL (pgvector + full-text + metadata, one database) ◄─────────┘
      │
      └─ emits kg.node.changed on the WEAVE bus (Broadcast agent refreshes running agents)
```

The data-flow story: a merge lands on `main` → the Ingestor asks git which files changed since the SHA it last
indexed → only those files are re-chunked → only chunks whose text actually changed are re-embedded → rows are
swapped in one transaction → the new SHA is recorded → a `kg.node.changed` event goes out. On the read side, a
question comes in → it is embedded → Postgres returns the best candidates from vector and keyword search → the
Qwen3 re-ranker re-scores them → the top few are packed into a cited context block for the model.

---

## 3. Decisions (options with pros and cons; see the decision log for what is chosen)

Each decision lists the realistic options with pros and cons. "Leaning" is a suggestion to discuss, not a choice.
Sections 4 onwards are drafted with the leaning options so the rest of the plan is concrete; they change if a
different option is picked.

### What should drive the choices

Answer these first; they decide most of the rest.

| Question | Why it matters |
|---|---|
| How much will we index? (one repo ~50k chunks, all product repos ~1–5M chunks?) | Small: almost any store works. Millions: needs a real ANN index and a server. |
| Who runs it? Laptop only, one shared team server, or a platform team (Kubernetes)? | Embedded stores are zero-ops but single-machine. Servers need backups, upgrades, monitoring. |
| Do we need exact keyword search too? (function names, error codes, config keys) | Embeddings alone miss exact identifiers. Some stores have good keyword search built in, some don't. |
| Must the index stay consistent with other metadata (commit SHA, access class, audit)? | Easier when vectors and metadata live in one transactional store. |
| Hard rule: code may not leave our network. | Rules out every hosted embedding / re-rank / vector-DB SaaS for restricted code. |
| GPU available? | Sets which embedding and re-rank model sizes are practical. |

### D1. Vector database

| Option | Type | Pros | Cons |
|---|---|---|---|
| **PostgreSQL + pgvector** | Extension to a relational DB (server) | Vectors, text, metadata and access rules in one row and one transaction, so an update is never half-visible. Hybrid search (vector + Postgres full-text) in one SQL query. Filters are plain `WHERE` clauses. Mature backups, HA, monitoring; most ops teams know it. Code graph can live in the same DB (plain tables or Apache AGE). Named in the WEAVE diagram. | A server to run. Pure vector speed is lower than dedicated engines at tens of millions of vectors. Postgres full-text is not true BM25 (ranking a bit weaker; ParadeDB's `pg_search` adds BM25 as another extension). HNSW index build on large tables is slow and memory-hungry. HNSW limited to 2,000 dims (`vector`) / 4,000 (`halfvec`). |
| **ChromaDB** | Embedded library or small server | Easiest start: `pip install`, a few lines of code, no server needed in embedded mode. Built-in metadata filters. Good for prototypes and demos. | Embedded mode is effectively one process; several processes writing (console, ingestor, agents) needs its server mode. Keyword search is basic (substring `$contains` filter, no ranked BM25 in the open-source local version as far as we know; check current docs). No transactions with our other data, so metadata sync is on us. Fewer ops tools (HA, backup) than Postgres. |
| **Qdrant** | Dedicated vector DB (Rust server) | Fast, strong filtering on payload fields, built-in hybrid (dense + sparse vectors with fusion), quantization to save memory, snapshots, scales out. Python client has a local in-memory/file mode for tests. Apache-2.0. | One more service to run, secure and back up. Metadata lives apart from relational data (no joins, no shared transaction). Team must learn its API and ops. |
| **Milvus** (or Milvus Lite) | Distributed vector DB | Built for billions of vectors, GPU indexes, many index types. Milvus Lite for local dev. | Cluster mode is heavy (etcd, object storage, message queue). Overkill at our size. |
| **Weaviate** | Vector DB with built-in BM25 | Hybrid BM25 + vector out of the box, good filtering, GraphQL/REST. | Another server, memory-hungry. Its vectorizer modules make it easy to call external embedding APIs by mistake. |
| **Elasticsearch / OpenSearch** | Search engine with kNN | Best keyword search (real BM25, analyzers for code tokens), mature, Veeam may already run it. | Heavy JVM cluster, high RAM. Vector features less smooth than dedicated DBs. Elastic licence terms vs OpenSearch (Apache-2.0) need checking. |
| **LanceDB** | Embedded columnar DB (files on disk) | Zero-ops like Chroma, but scales to large data on disk. Tables are versioned (nice fit for "versioned by commit SHA"). Full-text search built in. | Younger project, smaller community. Concurrent writers from several processes are limited. |
| **SQLite + sqlite-vec** | Extension to SQLite | One file, zero ops, WEAVE already uses SQLite. | One writer at a time. ANN support is young; mostly brute force. Small scale only. |
| **FAISS** | Library, not a database | Very fast vector search, CPU/GPU. | No persistence, metadata, filtering or updates beyond what we build ourselves. |
| **Keep today's LlamaIndex JSON store** | Files loaded into memory | Already works for design docs. | Whole index in memory, one writer, no real filters. Will not handle whole code repos. |

**Leaning: PostgreSQL + pgvector**, because it is the only option that keeps vectors, keyword search, metadata,
access rules and (later) the code graph in one transactional store, and it is what the diagram specifies.
**Pick ChromaDB or LanceDB instead** if the goal is the fastest working prototype on one laptop.
**Pick Qdrant instead** if we expect many millions of chunks or need the best vector speed and accept a second store.

### D2. Embedding model

| Option | Pros | Cons |
|---|---|---|
| **Qwen3-Embedding-0.6B** | Strong on code and text, 32k-token input (whole functions fit), instruction-aware queries, size-flexible output (1024 → 512 dims), local, Apache-2.0. Named in the diagram. | ~0.6B params: slower than small models on CPU; first full index of a big repo wants a GPU. |
| **Qwen3-Embedding-4B / 8B** | Better quality than 0.6B. | Needs a GPU for indexing **and** for every query. |
| **bge-small-en-v1.5** (today) | Very fast, tiny, already in use. | 512-token limit cuts long functions; English-only; weak on code identifiers. |
| **bge-m3** | Multilingual, 8k input, dense + sparse output in one model (useful for hybrid). | Not code-specialised; ~0.6B, similar speed to Qwen3-0.6B. |
| **jina-embeddings-v2-base-code / nomic-embed-code** | Trained specifically for code search. | Weaker on design-doc prose; check licences (some are non-commercial or need attribution). |
| **Hosted APIs** (Voyage code, OpenAI, Cohere) | Top quality, no local compute. | Code leaves the network: breaks the hard rule for restricted code. Per-token cost; vendor lock-in. |

**Leaning:** Qwen3-Embedding-0.6B, confirmed by the eval in phase 2 against bge-m3 and one code-specific model.

### D3. Model runtime ("transformer" layer)

| Option | Pros | Cons |
|---|---|---|
| **sentence-transformers** (on HF transformers + PyTorch) | One line to load embedders and cross-encoders; handles batching, normalisation, query prompts; supports almost every model. | PyTorch is a large install (~1–2 GB with CUDA). |
| **fastembed** (ONNX, today) | Light, fast on CPU, small install. | Limited model list; no Qwen3-Embedding or bge-reranker-v2-m3 support as far as we know (check current list). |
| **Raw HF transformers** | Full control. | We re-write pooling, batching, prompts ourselves. |
| **Text Embeddings Inference (TEI) server** | Fast, batched HTTP server; one GPU serves many clients; Python app stays light. | Another service to run (Docker). Overkill for one laptop. |
| **Ollama** | Easy local model serving. | Fewer embedding models, weak re-ranker support, less control. |

**Leaning:** sentence-transformers in-process to start; move to TEI if several machines share one GPU.

### D4. Re-ranker

| Option | Pros | Cons |
|---|---|---|
| **No re-ranker** | Simplest, fastest. | Noticeably worse top results; no good "docs don't cover this" score. |
| **bge-reranker-v2-m3** | Multilingual, 8k input, works as a sentence-transformers CrossEncoder. | ~568M params: ~1–2 s for 40 candidates on CPU (to be measured). |
| **Qwen3-Reranker-0.6B** | Same family as the embedder, strong scores. | Not a standard cross-encoder; needs custom loading code. |
| **ms-marco-MiniLM** (today) | Small and fast. | Trained on English web search; weak on code. |
| **Hosted (Cohere Rerank)** | High quality. | Code leaves the network. |

**Leaning:** bge-reranker-v2-m3, with Qwen3-Reranker tested in the eval.

### D5. Chunking

| Option | Pros | Cons |
|---|---|---|
| **Fixed windows** (N lines or tokens, overlap) | Trivial, any file type. | Cuts functions in half; hits often have no name or context. |
| **LangChain/LlamaIndex language splitters** | Ready-made, some language awareness. | Pulls in a framework; less control over boundaries and metadata. |
| **tree-sitter AST chunks** | One whole function/class per chunk, exact symbol and lines for citations, many languages, tolerates broken code. | We write the chunk rules per language (~200 lines); grammar packages to keep updated. |
| **Python `ast`** (today, for the code graph) | Built in. | Python only. |

**Leaning:** tree-sitter for code, existing section parser for design docs, fixed windows as the fallback for
other files (YAML, config).

### D6. RAG framework or our own code

| Option | Pros | Cons |
|---|---|---|
| **LlamaIndex** (today) | Many integrations; fast to start; already in the repo. | Hides the SQL/queries we need to control (hybrid, access filters, SHA versioning). Large dependency tree, frequent breaking changes. |
| **LangChain** | Biggest ecosystem. | Same hiding problem, more abstraction layers, frequent API churn. |
| **Haystack** | Clean pipeline model, good for production RAG. | Another framework to learn; still abstracts the store. |
| **Own small package** (`weave/rag/`) | Every query is visible, testable and auditable; few dependencies. | ~600 lines to write and maintain ourselves. |

**Leaning:** own small package, because WEAVE's audit and access rules need to see every query.

### D7. Keyword side of hybrid search (depends on D1)

| Option | Pros | Cons |
|---|---|---|
| **Store's built-in** (Postgres full-text, Qdrant sparse, Weaviate BM25) | No extra system. | Quality varies by store; Postgres FTS is not true BM25. |
| **Sparse vectors from the embedder** (bge-m3, SPLADE) | Learned keyword matching, same index. | Extra model output to store; weaker on rare identifiers than plain BM25. |
| **Separate BM25 engine** (OpenSearch, Tantivy) | Best keyword ranking. | Another system to run and keep in sync. |
| **None (vectors only)** | Simplest. | Misses exact identifiers and error codes. |

**Leaning:** the vector store's built-in keyword search, plus identifier splitting (camelCase / snake_case) at
ingest.

### Decision log

| # | Decision | Chosen | By / date |
|---|---|---|---|
| D1 | Vector database | **PostgreSQL + pgvector** | Project owner, 2026-12-02 |
| D2 | Embedding model | **Qwen3-Embedding-0.6B** (1024 dims, local) | Project owner, 2026-12-02 |
| D3 | Model runtime | **sentence-transformers via LlamaIndex `HuggingFaceEmbedding`; `transformers` directly for the re-ranker; CUDA PyTorch on the laptop** (follows from D2, D4, D6) | Project owner, 2026-12-02 |
| D4 | Re-ranker | **Qwen3-Reranker-0.6B**, custom post-processor (section 6.1) | Project owner, 2026-12-02 |
| D5 | Chunking | **LlamaIndex `CodeSplitter` (tree-sitter)** for code, `SentenceSplitter` for docs and config | Project owner, 2026-12-02 |
| D6 | Framework vs own code | **LlamaIndex** (`PGVectorStore`, `IngestionPipeline`, `QueryFusionRetriever`) with a thin `weave/rag/` layer | Project owner, 2026-12-02 |
| D7 | Keyword search | **Postgres full-text (`simple` config) + reciprocal-rank fusion** (section 6.2) | Project owner, 2026-12-02 |
| D8 | How colleagues access it | **Demo: the developer laptop serves the Knowledge API; Postgres stays private on the laptop** (section 13). A shared server comes later. | Project owner, 2026-12-02 |

---

## 4. Database (D1 = PostgreSQL + pgvector, D6 = LlamaIndex)

With LlamaIndex chosen, **LlamaIndex's `PGVectorStore` creates and owns the chunk table**; we add a few small
tables of our own around it. One Postgres database, `weave_knowledge`.

| Table | Owner | Holds |
|---|---|---|
| `data_code_chunks` | LlamaIndex `PGVectorStore` | One row per chunk: `text`, `metadata_` (JSON), `node_id`, `embedding` (1024 dims), `text_search_tsv` (full-text, because `hybrid_search=True`) |
| `data_design_chunks` | LlamaIndex `PGVectorStore` | Same shape, for design-doc sections (kept separate so code and docs can be searched apart or together) |
| docstore / ingestion-cache tables | LlamaIndex Postgres docstore + kvstore | Hash of each source file and each chunk, so unchanged files and unchanged chunks are skipped (no re-embedding) |
| `index_state` | ours | `(repo, branch) -> indexed_sha, model_id, updated_at`: which commit is searchable, with which embedder |
| `demo_tokens` | ours (demo only, section 13) | Token name, hash, created, revoked |

`PGVectorStore` settings (exact parameter names to confirm against the pinned version in phase 0):
`embed_dim=1024`, `hybrid_search=True`, `text_search_config="simple"` (keeps identifiers as written; `"english"`
would stem them), HNSW index with cosine distance, `halfvec` storage if the pinned version supports it.

**Metadata on every chunk** (stored in `metadata_`, filterable): `repo`, `branch`, `path`, `lang`, `kind`,
`symbol`, `start_line`, `end_line`, `commit_sha`, `blob_sha`, `access_class`.
We add one expression index ourselves: a trigram index on `metadata_->>'symbol'` (`pg_trgm`) for fuzzy symbol lookup.

What "versioned by commit SHA" means: every chunk carries the `commit_sha` and `blob_sha` it came from, and
`index_state` records exactly which commit is searchable. We keep the head of each indexed branch, not every
historical commit. An agent's own uncommitted edits are not in this index; agents see them through `read_file` and
the code-graph overlay (`codegraph.build_overlay`).

---

## 5. Code layout and main classes

New package `weave/rag/`, built on LlamaIndex. The old `weave/knowledge/index.py` (LlamaIndex + JSON files +
fastembed) is replaced in phase 4.

| File | What it contains | LlamaIndex piece it uses |
|---|---|---|
| `settings.py` | `PostgresSettings` (from `WEAVE_PG_HOST/PORT/DATABASE/USER/PASSWORD_FILE`), `VectorTableSettings` | – |
| `stores.py` | `code_store()`, `design_store()`, `index_state` helpers | `PGVectorStore`, Postgres docstore / kvstore |
| `embedder.py` | `make_embedder()`: Qwen3-Embedding-0.6B with its query instruction | `HuggingFaceEmbedding` (runs on sentence-transformers) |
| `chunking.py` | `splitter_for(path)`, `LineAndSymbol` transformation | `CodeSplitter` (tree-sitter), `SentenceSplitter` for docs and config files |
| `reranker.py` | `Qwen3Rerank`: our own post-processor (section 6.1) | `BaseNodePostprocessor` |
| `retriever.py` | `KnowledgeRetriever.search(query, ctx, k, source)` → `list[Hit]` | `VectorIndexRetriever` (dense + sparse), `QueryFusionRetriever` (RRF) |
| `packer.py` | `pack(hits, budget)` → one cited, untrusted-wrapped context block | – |
| `ingestor.py` | `Ingestor.full(repo)`, `Ingestor.incremental(repo)` | `IngestionPipeline` with docstore + cache |
| `eval.py` | Recall@k, MRR, latency on the golden set | – |

```python
@dataclass(frozen=True)
class AccessContext:
    caller: str                     # agent name or demo-token name, for audit
    allow_restricted: bool = False  # restricted chunks never reach an external model

@dataclass
class Hit:
    repo: str; path: str; start_line: int; end_line: int; symbol: str | None
    kind: str; source: str; commit_sha: str; text: str; score: float  # score = re-ranker relevance 0..1

class KnowledgeRetriever:
    def search(self, query: str, ctx: AccessContext, *, k: int = 8,
               source: str | None = None, repos: list[str] | None = None) -> list[Hit]: ...
```

Our code stays thin: LlamaIndex does storage, splitting, embedding calls and fusion; our code adds access filters,
line/symbol metadata, the Qwen3 re-ranker, packing, SHA tracking and audit.

---

## 6. Retrieval pipeline, step by step

1. **Access filter first:** build LlamaIndex `MetadataFilters` from the `AccessContext` and request
   (`access_class != restricted` unless allowed, `repo in [...]`, `source`). They apply inside both searches below.
2. **Dense search:** `index.as_retriever(vector_store_query_mode="default", similarity_top_k=40)`. The query is
   embedded with the Qwen3 query instruction.
3. **Keyword search (D7):** `index.as_retriever(vector_store_query_mode="sparse", sparse_top_k=40)`, which runs
   Postgres full-text (`text_search_tsv`, `ts_rank`) inside `PGVectorStore`.
4. **Fuse:** `QueryFusionRetriever([dense, sparse], mode="reciprocal_rerank", num_queries=1)` (RRF, no extra LLM
   queries).
5. **Re-rank:** `Qwen3Rerank` scores each (query, chunk) pair and returns a relevance between 0 and 1.
6. **Cut off** below the measured "not covered" threshold; keep the top `k` (default 8).
7. **Pack:** merge neighbouring hits from the same file, header `path:start-end @ commit_sha[:10] (symbol)`,
   stop at the token budget (default 6k), wrap in WEAVE's untrusted-data envelope (`agents.wrap`).
8. **Audit:** `audit.record(caller, "rag.search", ...)` with the query hash, hit paths and commit SHAs.

Starting numbers (40 / 40 / 8 / 6k) are guesses; the eval in phase 2 sets the real ones.

### 6.1 The Qwen3 re-ranker (D4)

Qwen3-Reranker-0.6B is **not a standard cross-encoder**: it is a small language model that is asked "does this
document answer the query? yes/no", and the relevance is the probability of "yes". So LlamaIndex's
`SentenceTransformerRerank` cannot load it directly. Plan:

- Write `Qwen3Rerank(BaseNodePostprocessor)`, ~50 lines: load the official `Qwen/Qwen3-Reranker-0.6B` weights with
  `transformers`, build the prompt from the model card, read the "yes"/"no" token logits, score = P(yes).
- Use the **official weights only**, not community "converted" copies (supply-chain rule).
- Pin the `transformers` version that the model card names; test that scores for a known relevant / irrelevant pair
  come out high / low.
- A plus: the 0..1 score makes the "not covered" threshold easier to set than raw cross-encoder logits.

### 6.2 Keyword search details (D7)

- `text_search_config="simple"`: no stemming and no stop-word removal, so `RestoreJob` and `restore_pvc` stay
  searchable as written.
- **Known gap:** `PGVectorStore` builds `text_search_tsv` from the chunk text only, so `restorePvc` is one token and
  a search for "restore pvc" will not match it by keyword (vector search usually still finds it). If the eval shows
  identifier misses, add our own extra `tsvector` column with split identifiers (camelCase / snake_case) and a small
  custom sparse query. Not done up front: measure first.

---

## 7. Ingestion, step by step

**Triggers:** for the demo, a manual `python -m weave rag-ingest <repo>` plus the existing 15-second poll
(`orchestrator.watch_knowledge`). The merge webhook comes with the shared server.

**Pipeline per repo / branch** (one LlamaIndex `IngestionPipeline` per store):

1. Read `indexed_sha` from `index_state`; read the new head SHA.
2. `git diff --name-status -z indexed_sha..new_sha` → added / modified / deleted / renamed files
   (first run: every file counts as added).
3. Skip deny-listed paths (`policy.hidden`). **Demo rule:** restricted paths are skipped too (section 13).
4. Each file becomes one LlamaIndex `Document` with `doc_id = "<repo>:<branch>:<path>"` and the file metadata.
5. Transformations:
   - code files → `CodeSplitter(language=...)` picked by extension (tree-sitter);
   - design docs → existing section parser, then `SentenceSplitter` (~300 tokens);
   - YAML / config / other text → `SentenceSplitter` with line windows.
   - then `LineAndSymbol` (ours): adds `start_line`, `end_line` and the enclosing function/class name to each chunk,
     because citations need exact lines and `CodeSplitter` does not add them itself (to confirm in phase 1);
   - then the Qwen3 embedder.
6. `docstore_strategy=UPSERTS`: a file whose hash is unchanged is skipped; a changed file's old chunks are deleted
   and replaced. The ingestion cache skips re-embedding chunks whose text did not change.
7. Deleted files: `vector_store.delete(ref_doc_id)` and docstore delete.
8. Update `index_state.indexed_sha`, then publish `kg.node.changed` on the WEAVE bus with the changed files.

**Model change:** index into a new table (for example `data_code_chunks_v2`) with the new model, run the eval, then
switch `settings.py`. Nothing goes down during the switch.

### 7.1 Things to verify in phase 0–1 (LlamaIndex-specific)

| Check | Why |
|---|---|
| `CodeSplitter` chunk boundaries | It packs AST nodes up to a size limit; it is not strictly "one function per chunk". Check that functions are not cut mid-body too often. |
| Line numbers on chunks | Needed for citations. If not provided, `LineAndSymbol` computes them from character offsets. |
| tree-sitter grammar package | Recent LlamaIndex uses `tree-sitter-language-pack`; confirm our languages (Python, Go, TS, C#, C++) load. |
| ~~`PGVectorStore` options~~ | **Verified in phase 0** (see 7.2). |
| ~~Metadata filters in sparse mode~~ | **Verified in phase 0:** filters apply to both dense and full-text queries. |
| Version pinning | LlamaIndex packages change often: pin exact versions in `uv.lock`, upgrade deliberately. |

### 7.2 Phase 0 results: verified facts about llama-index-vector-stores-postgres 0.10.0

Read from its source and each one pinned by a test in `tests/rag/test_vector_table.py`.

| Fact | Consequence in our code |
|---|---|
| Options exist as named: `hybrid_search`, `text_search_config`, `use_jsonb`, `use_halfvec`, `hnsw_kwargs`, `indexed_metadata_keys`, `engine`/`async_engine` | Used in `weave/rag/vector_table.py` |
| With `use_halfvec=True` the default HNSW operator class is `halfvec_l2_ops`, but queries order by cosine (`<=>`), so the index is never used | We always pass `halfvec_cosine_ops`; a test proves the planner uses our index |
| Setup errors (schema, extension, table, index) are only logged unless `initialization_fail_on_error=True` | We set it to `True` |
| Filter keys and values are pasted into SQL unescaped (SQL injection) | `weave/rag/filters.py` allows only a quote-free character set |
| EQ/NE filters cast to `float` when the value looks numeric (`"2024"`) and crash on non-numeric rows | `FilterBuilder.equals/not_equals` use the text-only IN / NOT IN path |
| `str()` of a SQLAlchemy URL hides the password; `PGVectorStore` calls `str(connection_string)` | We pass ready-made engines built from `URL.create` |
| `_create_hnsw_index` pops keys out of the `hnsw_kwargs` dict it is given | `VectorTableSettings.hnsw_kwargs` returns a new dict on every call |
| No public setup method; `add()`/`query()` call private `_initialize()` | `VectorTable.setup()` calls it; a test pins that it still works |

Postgres `simple` full-text behaviour (Postgres 16.12, observed): `RestoreJob` → `restorejob`; `restore_pvc` →
`restore` + `pvc`; `restorePvc` → `restorepvc` (camelCase not split); `src/restore/k8s/pvc.py` → **one token**, so
keyword search never matches parts of paths (vector search and path metadata filters must cover that); no stemming;
a query of only punctuation returns nothing.

Environment note: the project `.venv` sits inside OneDrive, which turns folders into read-only cloud placeholders.
That broke a package upgrade halfway in phase 0 (fixed by hand). Recommended: move the environment out of OneDrive
(`UV_PROJECT_ENVIRONMENT=C:\weave-data\venv`) before phase 1 installs PyTorch.

---

## 8. Security rules (non-negotiable)

- Deny-listed paths (`.git`, `.env`, keys, ...) are **never stored**.
- Restricted paths are stored with `access_class='restricted'` and filtered out unless the caller is allowed. They
  never go into a prompt for an external model.
- Embedding and re-ranking run **locally**. No code or query leaves the machine.
- Every search is audited. Retrieved text is wrapped as untrusted data before any model sees it.
- The Postgres password lives in a file outside git and OneDrive (`C:\weave-data\secrets\pg_password`, created by
  `python -m weave rag-secret`), Vault later. Nothing hard-coded.
- The DB listens on localhost only in the default `docker-compose.yml`.

---

## 9. What can fail, and what happens

| If this fails | What breaks | What we do |
|---|---|---|
| Postgres is down | Semantic search | Tools return "knowledge service unavailable"; agents fall back to `search_code` (git grep) and `find_symbol`. Ingest retries on the next poll. |
| Model files missing | Indexing and search | Fail at startup with a clear "run `python -m weave fetch-models`" message. |
| Ingest crashes mid-file | Nothing visible | Each file is one transaction; `indexed_sha` only moves when the whole diff is done, so the next run redoes it. |
| Index is behind `main` | Slightly stale answers | Every hit carries its `commit_sha`; the packer warns when it differs from the agent's base SHA. |
| Re-ranker is slow on CPU | Query latency | Lower the candidate count (40 → 20) or run the service on a GPU box. |

---

## 10. Phases

| Phase | Deliverable | Done when |
|---|---|---|
| 0 | `docker-compose.yml` + Postgres image (pgvector), schema migrations, `WEAVE_PG_*` settings | **Done 2026-12-02**: `migrate()` runs clean on an empty DB and twice in a row; 215 tests in `tests/rag/` |
| 1 | `CodeChunker`, `DocChunker`, `Embedder`, `PgStore`, full `Ingestor` run | Demo repo `k8s-restore` fully indexed; tests for chunk boundaries per language |
| 2 | `Reranker`, `Retriever`, `ContextPacker`, `eval.py` + golden set (≥ 50 questions per repo) | Recall@10 and MRR reported; beats today's design-doc search on its own questions; latency measured |
| 3 | Incremental ingest by SHA diff, `kg.node.changed`, poll + post-merge trigger | Changing one function re-embeds only that function's chunk(s) |
| 4 | Wire into `mcp_server.py` (`search_designs`, new `search_code_semantic`), agent tool + `policy.toml` entry (L0), move design docs into `PGVectorStore`, remove the JSON-file index, fastembed and BM25 packages | Existing tests pass; old `vectors/` folder no longer used |
| 4D | Demo sharing (section 13): MCP over streamable HTTP, per-colleague bearer tokens, TLS, firewall rule, `serve --demo` command | A colleague's Claude Code on another machine gets cited search results; a request without a valid token is refused and audited |
| 5 | Code graph from SQLite into the same Postgres | `find_symbol` / `callers_of` / `impact` answer from Postgres |

**Phase 5 choice (recommendation):** start with plain `nodes`/`edges` tables and recursive SQL, because every graph
question we ask today is 1–2 hops (callers, tests, impact). Add Apache AGE (Cypher queries, as in the diagram) only
when we need deeper graph queries. Simpler to run, and AGE can be added later without changing the tables' meaning.

---

## 11. Testing

- Unit tests for chunk boundaries per language (a function is one chunk, a 2,000-line function is split with
  overlap, broken syntax still chunks).
- Store and retriever tests run against a real Postgres in a container (same image as production), not a mock.
- Ingest tests on a small git repo: commit, change one function, check that exactly one chunk is re-embedded.
- Security tests: a deny-listed file never appears in `chunks`; a restricted chunk never comes back without
  `allow_restricted`.
- Eval runs in CI on the golden set; a drop in Recall@10 fails the build.

---

## 12. Open questions (decide before phase 1)

1. Which repos and languages go first? (Sets which tree-sitter grammars we test properly. For the demo they must
   contain no security-restricted code; see section 13.)
2. ~~Is there a GPU box for the first full index?~~ Answered: the developer laptop has an NVIDIA RTX 1000 Ada
   (6 GB VRAM), enough for the 0.6B embedder and the re-ranker together.
3. ~~Where does Postgres run?~~ Answered for the demo: Docker on the developer laptop (section 13).
4. Who writes the golden question set? It needs people who know the product code.
5. Does the security team need to approve a laptop serving code search on the corporate network, even for a demo?

---

## 13. Demo setup: the laptop serves the Knowledge API (chosen, D8)

A temporary setup so 2–3 colleagues can try the RAG search from their own machines. Not the long-term home.

### Hardware (measured 2026-12-02)

| Part | Value | Consequence |
|---|---|---|
| GPU | NVIDIA RTX 1000 Ada laptop, 6 GB VRAM, CUDA driver installed | Qwen3-Embedding-0.6B (~1.2 GB) + bge-reranker-v2-m3 (~1.1 GB) fit together. 4B/8B embedders do not fit unless quantised. |
| CPU | Intel Core Ultra 7 165H, 16 cores / 22 threads | Fine fallback for queries. |
| RAM / disk | 64 GB / ~1.4 TB free | No limits for the demo. |
| Docker | Docker Desktop installed (WSL2) | Start it before running Postgres. |

### Shape

```
Colleague's machine (Claude Code / IDE)
   │  corporate network or VPN, HTTPS, bearer token
   ▼
Laptop  :8443  Knowledge API (MCP over streamable HTTP), runs natively on Windows
   │           ├─ checks the token, audits every search
   │           ├─ embeds the question + re-ranks on the laptop GPU (CUDA PyTorch)
   │           └─ read-only: search tools only, nothing can write
   ▼
Laptop  127.0.0.1:5432  PostgreSQL + pgvector in Docker (bound to localhost: never reachable from other machines)
```

### Rules for the demo

- **Only non-restricted repos are indexed.** Restricted paths are not stored at all on the laptop (stricter than the
  normal "store but filter" rule), and deny-listed paths are never stored anyway.
- **Postgres listens on `127.0.0.1` only.** The port is never published to the network.
- **The API is read-only.** It exposes search and lookup tools only, same as today's `weave/mcp_server.py`.
- **One token per colleague**, random, shown once, stored hashed. Every search is audited with the token's name, so
  we know who searched what. Revoking a token cuts that person off at once.
- **TLS on the API.** Preferably a certificate from the company CA; otherwise a self-signed one that colleagues trust
  through `NODE_EXTRA_CA_CERTS` (Claude Code is a Node app).
- **Windows firewall:** one inbound rule for TCP 8443 on the **Domain** profile only (never Public), ideally limited
  to the colleagues' subnet.
- **Use the laptop's DNS name, not its IP**, because the IP changes between office, Wi-Fi and VPN.

### What a colleague does

```
claude mcp add --transport http weave-knowledge https://<laptop-hostname>:8443/mcp \
  --header "Authorization: Bearer <their-token>"
```

They need no Postgres, Python, models or GPU.

### Known limits

- Works only while the laptop is on, awake and on the corporate network. Disable sleep during demo sessions.
- Corporate VPNs often block laptop-to-laptop traffic. **Test reachability first** from one colleague's machine
  (`Test-NetConnection <laptop-hostname> -Port 8443`) before building the rest of the demo plumbing.
- One GPU, one process: fine for a few people, not for a team.

### Code changes needed (phase 4D)

1. `mcp_server.py`: add the streamable HTTP transport next to stdio, with a token check on every request.
2. A small token store (create / list / revoke) and `rag.search` audit events carrying the token name.
3. A `python -m weave serve --demo --port 8443 --cert ... --key ...` command that refuses to start if Postgres is not
   bound to localhost or if any indexed chunk is restricted.

### Ending the demo

Delete the firewall rule and revoke all tokens. Moving to a shared server later reuses the same API and database
schema: only the host changes (option 2 in the sharing discussion: the laptop indexes on its GPU, the server serves).
