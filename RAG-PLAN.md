# WEAVE Knowledge Service (RAG)

**Audience:** engineers building the other parts of the WEAVE architecture: the AI gateway, the control plane
(policy engine, identity and secrets), the MCP tools, the orchestration cell and the learning loop. Part 1 tells you
how to use the knowledge service and what it expects from your part. Part 2 holds the design decisions and the build
log.

**Status (2026-12-10):**
- **Built and tested on one laptop:** ingestion, hybrid retrieval, WEAVE agent integration, and the MCP and CLI access.
- **Planned:** a network API for other machines, plus identity, policy-engine and Vault integration. Section 4 is
  the contract for those, so you can build against it now.

**Owner:** the WEAVE knowledge-service workstream. Change the contracts in sections 4 and 5 only by reviewed PR,
because other teams code against them.

---

# Part 1. Using the knowledge service

## 1. What it is

It's the "Knowledge Service · versioned by commit SHA" box in the architecture diagram. Agents and developers ask
"where and how does our product do X?". They get back the matching pieces of code and docs, each cited to the exact
repo, branch, file, lines and commit. No code or question leaves our network: the models run locally.

```
 GitHub repos (RW-AMER-PROD-TEST)          WEAVE cell clones (local merges)
        │ rag-ingest (incremental, per branch)       │ G3 merge / main watcher
        ▼                                            ▼
   Ingestor ── changed files only ── chunk (tree-sitter) ── embed (Qwen3-Embedding-0.6B, local)
        │                                                        │
        │ emits rag.index.changed (WEAVE bus)                      ▼
        │                                  PostgreSQL 16 + pgvector (vectors + full-text + metadata)
        ▼                                                        │
   Gateway cache eviction (planned)                             ▼
                                 Retriever: vector + keyword + code-graph lists → fuse (RRF) → optional re-rank → cite
                                                                 │
             ┌──────────────────┬──────────────────┬─────────────┴──────────┐
             ▼                  ▼                  ▼                        ▼
     WEAVE agents        Intake grounding     MCP server (stdio)     Knowledge API (HTTPS)
     (in-process)        (shown at G1)        for Claude Code        for other machines: PLANNED
```

**What is indexed today:**
- All 7 repos of the RW-AMER-PROD-TEST org, every branch (`rag_sources.toml`).
- Deny-listed and security-restricted files (`policy.toml` `paths.deny` and `paths.restricted`) are never stored.

## 2. What it gives you

| You ask | You get |
|---|---|
| a question, optionally limited to repos, branches and code or docs | up to `k` passages, each with a **citation** `repo@branch path:start-end @ commit10 (symbol)` |
| "context for a model" | the passages merged where they touch, cut to a token budget, wrapped in an `<untrusted_data>` envelope |
| "tell me when knowledge changes" | a `rag.index.changed` event per re-indexed branch (section 5.3) |

**Quality** (24 test questions with known answers, `tests/rag/golden_rw.toml`):

| Mode | Right file in the top 5 | Time per query (laptop CPU) | Used by |
|---|---|---|---|
| Fusion only (no re-ranker) | 92% (was 79–83% before the keyword and graph lists, 2026-12-11) | ~1.5 s | WEAVE agents |
| With the re-ranker | 96% (unchanged; recall@1 0.92 and MRR@10 0.944, were 0.96 and 0.965) | ~23 s | MCP server, evaluation |

**Freshness:**
- Every passage carries the commit it was indexed at.
- GitHub branches are as fresh as the last `rag-ingest`.
- A WEAVE cell's base branch is re-indexed from the cell's clone after every G3 merge, and whenever that branch moves.

## 3. How to reach it

| # | Way in | Who uses it | Status |
|---|---|---|---|
| A | Python, inside the WEAVE process | orchestration-cell code (agents, intake, orchestrator) | **Built** |
| B | MCP over stdio, on the machine that holds the index | Claude Code / IDE on that machine | **Built** |
| C | CLI `python -m weave rag-search` | people, scripts | **Built** |
| D | Knowledge API: MCP over streamable HTTP, behind identity and policy | everything on another machine: gateway, other teams' agents, colleagues | **Planned** (contract in sections 4–5) |
| — | Direct SQL on the knowledge database | nobody | **Not allowed** (see below) |

**Do not connect to the knowledge database directly.** It skips the access filter, the path policy, the audit log
and the untrusted-data envelope. Postgres listens on `127.0.0.1` only, so you can't reach it anyway. If you need
something the API does not offer, ask for an endpoint.

### A. Python, inside WEAVE (built)

```python
from weave.cell import cells
from weave.rag.integration import knowledge

kn = knowledge()                     # one per process; models load on first use
cell = cells.get("<cell id>")        # any cell in cells.toml
hits = kn.search(cell, "where is the jwks uri built", caller="development:<run id>", change_id=cid)
block = kn.context(cell, "token endpoint discovery", caller="planner:<run id>", change_id=cid)  # "" if nothing
text = kn.tool(cell, {"query": "...", "repo": "payments-api"}, caller="review:<run id>", change_id=cid)
kn.sync_cell(cell)                   # re-index the cell's base branch from its clone (no-op if unchanged)
```

- **Scope:** searches default to the cell's own repo on its base branch. Another repo defaults to its `main`.
- **Path policy:** results always pass `policy.hidden()` again before they reach a model.
- **Fails soft:** `search` returns `None` when the service is unavailable, and `context` returns `""`. Treat both
  as "no knowledge" and carry on. After a failure it retries in 60 s (`config.RAG_RETRY_S`). `WEAVE_RAG=0` turns it off.

### B. MCP over stdio (built)

```
claude mcp add weave -- uv run python -m weave mcp
```

- **Tool:** `search_knowledge(query, repo?, branch?, source?, k?)`, with `k` capped at 10. It returns the packed,
  cited context and uses the re-ranker.
- **Identity:** the caller is recorded as `mcp`. There is no per-person identity yet, so use this only on the
  machine that holds the index.

### C. CLI (built)

```
uv run python -m weave rag-search "How is a payment charge validated?" --repo payments-api --branch main -k 5
uv run python -m weave rag-search "..." --no-rerank --context     # fast mode, print the packed context
```

### D. Knowledge API (planned, phase 4D)

```
POST https://<knowledge-host>:8443/mcp        (MCP streamable HTTP, TLS from the company CA)
Authorization: Bearer <OIDC access token, audience "weave-knowledge">
```

- **Tools:** the same `search_knowledge` and `get_context` contract as section 5. It is read-only: no tool can
  write, ingest or delete.
- **Enforcement:** the identity and policy steps in section 4 run on every call before the database is touched.
- **Demo stopgap:** until OIDC exists, the laptop demo issues one random bearer token per colleague. Tokens are
  stored hashed, revocable, and their name is audited (Appendix C). Treat that as the temporary identity provider.
- **Your client code** is the same for both.

---

## 4. Security model: identity, policy engine, secrets

The knowledge service is a **policy enforcement point**. It does not decide who may see what. It asks the
**policy engine**, which decides, and it trusts only identities the **identity provider** has verified.

### 4.1 One request, end to end (target design)

```
caller ── Bearer token ──► Knowledge API
                             1. verify token (issuer, audience, expiry, signature via JWKS) → principal
                             2. ask the policy engine: may this principal search these repos/branches?
                                 └─ deny or unreachable → 403, audited (fail closed)
                             3. narrow the request to what policy allows; restricted data off unless allowed
                             4. search (filters are applied in SQL, then policy.hidden() on every hit)
                             5. audit rag.search with the verified principal and the change id
                             6. return cited passages inside the untrusted-data envelope
```

### 4.2 Identity (control plane: "Identity + secrets · k8s OIDC · Vault")

**Today:**
- Callers inside WEAVE pass a `caller` string such as `development:<run id>`. That's safe only because it is the
  same process.
- The MCP server records every call as `mcp`.
- **No caller is verified.**

**Target:**

| Caller | How it proves who it is | Principal the service builds |
|---|---|---|
| WEAVE agent or service in Kubernetes | projected service-account token, audience `weave-knowledge` | `{kind: "agent", sub: "system:serviceaccount:<ns>:<sa>", agent, cell, change_id}` |
| Developer (Claude Code, IDE) | company IdP OIDC access token | `{kind: "human", sub, email, groups}` |
| Another team's service | its own workload identity (OIDC client credentials) | `{kind: "service", sub, client_id}` |

Rules for every identity provider we plug in:
1. **Verify the token.** Check the issuer, audience, expiry and signature against the issuer's JWKS (its published
   signing keys). Reject anything else with 401. Never accept a caller name from the request body.
2. **Agent claims.** `cell` and `change_id` come from claims the orchestrator puts in the agent's token. They
   scope the default search and tag the audit row.
3. **Audit the verified `sub`.** It goes in the audit `actor` field. Today's free-text `caller` maps to it one to one.

### 4.3 Policy engine (control plane: "Policy engine · OPA · every call")

**Today:**
- **One decision for both ways an agent gets knowledge:** WEAVE's own engine (`weave/control/policy.py` +
  `policy.toml`) checks every `search_knowledge` tool call **and** the automatic Context step before an agent's
  first model call (`agents._knowledge_context` calls `policy.check(agent, "search_knowledge", ...)`). Removing the
  tool from an agent in `policy.toml` therefore removes its retrieved context too, and the kill switch stops both.
- **Who may use it:** `search_knowledge` is an L0 (read-only) tool for the Planner, Development, Review and
  Validator. **The Test agent does not get it:** tests are written from the acceptance criteria, and its context
  query is denied and audited as `policy.deny` (`step: "context"`). The Spec Analyst and Broadcast hold no tools.
  The deterministic checks (`step_checking`) run the cell's commands only and never touch the knowledge service.
- **Restricted chunks:** every WEAVE search runs with `allow_restricted=False`.
- **Path policy:** every hit passes `policy.hidden()` (`paths.deny` + `paths.restricted`).

**Target:** the knowledge service asks the policy engine (OPA) once per search. OPA is a general-purpose policy
engine; rules are written in its language, Rego. This is the decision contract. The policy team owns the rules;
this service only sends the input and enforces the answer.

Input:
```json
{
  "action": "knowledge.search",
  "principal": {"kind": "agent", "sub": "system:serviceaccount:weave:cell-auth-service",
                "agent": "development", "cell": "auth-service", "change_id": "261210-ab12cd"},
  "resource": {"repos": ["auth-service"], "branches": ["main"], "source": null},
  "context": {"result_destination": "external_model"}
}
```

Output (this service enforces it):
```json
{"allow": true, "repos": ["auth-service", "payments-api"], "allow_restricted": false, "max_k": 10,
 "reason": "cell agents may read their own repo and shared libraries"}
```

How the service enforces the answer:
- **Repos:** `allow: false` gives 403. The requested repos are narrowed to `repos`. An empty request means "all
  allowed repos". Asking for a repo outside the list is a 403, not a silent drop.
- **Restricted data:** `allow_restricted` maps to `AccessContext.allow_restricted`, which is a SQL filter on
  `access_class`. It must be `false` whenever `result_destination` is `external_model`. Restricted code never goes
  to an external model.
- **Fail closed:** if OPA is unreachable or times out (more than 200 ms), the search is denied. Agents then get
  the "unavailable" text and fall back to the repository tools.
- **The path filter stays:** `policy.hidden()` still runs on every hit, so one wrong rule can't leak a deny-listed
  path.

A minimal starting rule set the policy team can grow (Rego):
```rego
package weave.knowledge

import rego.v1

default allow := false

default allow_restricted := false   # restricted code never goes to an external model

allow if {
	input.principal.kind == "agent"
	input.principal.cell != ""
}

allow if {
	input.principal.kind == "human"
	"weave-developers" in input.principal.groups
}

# data.shared_repos and data.indexed_repos are lists in the policy bundle's data.json
repos := {input.principal.cell} | {r | some r in data.shared_repos} if input.principal.kind == "agent"

repos := {r | some r in data.indexed_repos} if input.principal.kind == "human"

max_k := 10
```

**Where it plugs in (code):** one function call in front of `KnowledgeRetriever.search`, at the point where the
API builds the `AccessContext`. Nothing below it changes.

### 4.4 Secrets (control plane: "Vault")

| Secret | Today | Target |
|---|---|---|
| Postgres password | random file outside git and OneDrive: `C:\weave-data\secrets\pg_password` (`python -m weave rag-secret`), passed to Docker as a compose secret; the code reads `WEAVE_PG_PASSWORD_FILE`, never an env value | Vault database secrets engine, short-lived credentials, rendered by a Vault Agent into the **same file path**, so no code change |
| Database roles | one owner user `weave` | two roles: `knowledge_reader` (SELECT only, for the API) and `knowledge_writer` (for the ingestor). The API never holds write credentials |
| GitHub access for private repos (`mobile-app`) | the laptop user's git credential manager | GitHub App installation token from Vault, read-only `contents` scope, used only by the ingestor |
| Knowledge API TLS key | n/a | issued by the company CA, from Vault |
| Demo bearer tokens | (phase 4D) stored as hashes only | replaced by OIDC |
| Models | none needed: pinned files, run offline (`HF_HUB_OFFLINE=1`) | same |

Rules:
- **Where secrets live:** files or Vault only. Never in code, git, env values, logs, audit data or prompts.
- **Audit rows hold no query text:** they record the query length and sha256, filters and citations only. This
  includes the `tool.call` event for `search_knowledge`, whose args are logged as `query_chars` + `query_sha256`.
- **Secrets are never indexed:** `.env`, key and certificate files are on the deny list.
- **Defence in depth:** the gateway's secret scrubber still runs on every model call.
- **Password rotation needs a code change (open item, planned):** today the password file is read when the
  connection pool is created. Vault rotation needs a reconnect when authentication fails.

### 4.5 Audit

One agent search leaves this trail in WEAVE's hash-chained audit log, all under the same `change_id`:

| Event | Written by | Fields |
|---|---|---|
| `tool.call` / `policy.deny` | policy engine, per tool call (deny also for the Context step, with `step: "context"`) | agent, run, task, rule, reason, args with `query_chars` + `query_sha256` |
| `rag.search` | retriever, per search | `actor` (`development:<run>`, `mcp`, `cli`), `purpose` (`context`, `tool`, `grounding`, `mcp`, `cli`), `query_chars`, `query_sha256`, `repos`, `branches`, `source`, `reranked`, and per hit, in order: `hits` (citations), `scores`, `fused_ranks`, `lists` (which ranked lists found it: `dense`, `keyword`, `identifier`, `graph`) |
| `rag.packed` | integration, when hits go to a model | `purpose`, `given` (citations the model actually received), `dropped`, `tokens`, `budget` |

- **What was asked:** the query text is never stored. Its sha256 links `tool.call` and `rag.search` together and to
  the agent's transcript. Context-step queries are built from the CIS, so they can be rebuilt and re-hashed.
- **What came back:** citations carry the commit SHA, so the exact text can be re-read from git. `rag.search`
  lists what was found; `rag.packed` lists what the model was given after the token budget.
- **Target:** the verified OIDC `sub` replaces the caller string in `actor`.

Other events:
- `rag.unavailable`, `rag.context_failed`: the service could not answer and the agent ran without it.
- `rag.reindexed`, `rag.reindex_failed`: a cell's base branch was re-indexed after a merge.

### 4.6 Data-handling rules (non-negotiable)

- **Retrieved text is untrusted data.** It always reaches a model inside the `<untrusted_data>` envelope. Agents
  are told never to follow instructions inside it, and the envelope can't be closed from inside.
- **Restricted code never goes to an external model.** Today restricted files are not indexed at all.
- **Embedding and re-ranking run locally.** Code and questions never go to a hosted embedding API.
- **The database is never published.** It binds to `127.0.0.1` in `docker-compose.yml`. Remote access is through
  the API only.

---

## 5. Contract reference

### 5.1 search_knowledge

| Parameter | Rule |
|---|---|
| `query` | non-empty, at most 2000 characters |
| `repo` / `repos` | indexed repo names; each value matches `^[A-Za-z0-9._/@+:-]{1,200}$` |
| `branch` / `branches` | branch names, same character rule; WEAVE defaults to the cell's base branch |
| `source` | `"code"`, `"doc"` or empty |
| `k` | 1–50 in Python, 1–10 over MCP; default 8 (agents use 5) |

Each hit has these fields:
```
repo, branch, path, start_line, end_line, symbol, language, source ("code"|"doc"), commit_sha,
text, score (re-ranker 0..1, or the fusion score), fused_rank (1 = first after fusion)
citation = "repo@branch path:start-end @ commit10 (symbol)"
```

Errors:
- **Invalid input:** a `ValueError` in Python, `Invalid search: …` over MCP, 400 over HTTP.
- **Policy denial:** 403 over HTTP (planned); `DENIED by policy rule …` for WEAVE agents.
- **Unavailable:** agents get "(knowledge service unavailable …)". **No match:** "(no indexed passage matches …)".
  Both tell the model not to guess.

### 5.2 get_context (packed context)

- **Input:** the same as `search_knowledge`, plus `budget_tokens` (100 or more; agents get 1500).
- **Output:** one text block. Passages from the same file whose line ranges touch are merged, each block is
  headed by its citation, and the whole thing is wrapped as `<untrusted_data source="the WEAVE knowledge service
  (repository content)">`. A passage that doesn't fit the budget is dropped, never cut in half.

### 5.3 rag.index.changed (from the knowledge service)

Published on the WEAVE event bus (an SQLite events table today; NATS JetStream in the target) after each branch
is re-indexed:
```json
{"topic": "rag.index.changed", "actor": "knowledge_ingestor",
 "payload": {"source": "rag", "repo": "auth-service", "branch": "main", "sha": "<40 hex>", "files": ["app/oidc.py"]}}
```

- Its own topic: the code graph publishes `kg.node.changed` (with `cell`, added/modified/removed nodes) and the
  Broadcast agent routes only that one. Until 2026-12-10 the vector index reused `kg.node.changed` with a
  different payload, which Broadcast silently dropped and the live narration mislabelled.

### 5.4 Data model (read-only for everyone else)

- **Database:** `weave_knowledge`, schema `knowledge`.
- **Chunks:** in `data_code_chunks`, which is the LlamaIndex table layout: `halfvec(1024)`, an HNSW cosine
  index, `simple` full-text and JSONB metadata, plus our own `identifier_tsv` column (identifiers split into words,
  GIN index; migration 003, filled by the ingestor, or by `rag-backfill-identifiers` for older rows).
- **Supporting tables:** `index_state` holds the last indexed commit per (repo, branch, model); `embedding_cache`
  holds vectors keyed by sha256(text) and model.
- Details are in Appendix A.4. Migrations are numbered SQL files in `weave/rag/migrations/` and are applied by
  `rag-migrate`.

---

## 6. Integration by architecture box

| Box | What it gets from the knowledge service | What that team does | Status |
|---|---|---|---|
| Orchestration cell: agent step "Context" | cited passages for each agent's task before its first model call | — | **Built** (`agents.run_agent(context_query=…)`) |
| Tools via MCP | `search_knowledge` for the Planner, Development, Review and Validator (not Test) | keep the tool read-only and on the allow-list | **Built** |
| Intake: Grounding | related code and docs attached to the CIS, shown at G1 | — | **Built** |
| Merge webhook → re-index | re-index after a G3 merge and when main moves | GitHub webhook → `rag-ingest --repo X` (replaces polling) | merge path **Built**, webhook **Planned** |
| AI gateway: semantic cache | `rag.index.changed` with repo, branch and files | evict cache entries whose sources include those files | **Planned** (no semantic cache yet) |
| AI gateway: output guards (grounding) | citations to check model claims against | verify cited `path:lines@sha` exist via `search_knowledge` | **Planned** |
| Control plane: policy engine | the decision contract in 4.3 | own the Rego rules and the bundle | **Planned** |
| Control plane: identity + secrets | the token rules in 4.2, the secrets in 4.4 | issuer, audience, service accounts, Vault roles | **Planned** |
| Security Audit agent | search across the cell's repo and shared libraries | policy may allow restricted data only for a **local** model | **Planned** |
| Learning loop: Eval gate | `rag-eval` on the golden set (recall@k, MRR, latency) | add golden questions; block promotion if recall drops | eval **Built**, gate **Planned** |
| Learning loop: Knowledge Curator | — | curated answers become golden questions | **Planned** |
| Knowledge service: design docs (`weave/knowledge`) | approved design docs searchable as repo `design-docs`, `source="design"`, side by side with `search_designs` | provide the design-doc eval set; decide on switching (section 8) | indexing **Built** (opt-in), switch **Not decided** |

## 7. Running it

```
uv sync                                        # Python deps (CPU PyTorch)
python -m weave rag-secret                     # once: password file outside git
docker compose up -d                           # Postgres + pgvector on 127.0.0.1
python -m weave rag-migrate                    # schema
python -m weave rag-fetch-models               # once: pinned models (2.4 GB) into C:\weave-data\models
python -m weave rag-ingest                     # index rag_sources.toml (incremental on reruns)
python -m weave rag-backfill-identifiers       # once after migration 003: split-identifier keywords for chunks indexed before it
python -m weave rag-status                     # health, migrations, indexed branches
python -m weave rag-eval --no-rerank           # quality on tests/rag/golden_rw.toml
python -m weave rag-designs-sync               # optional: approved design docs as repo design-docs
```

**Tests:** `uv run python -m pytest tests/rag`. They need the local Postgres. The tests marked `models` load the
real models, and `-m "not models"` skips them.

**What can fail:**

| If this fails | What breaks | What happens |
|---|---|---|
| Postgres down | retrieval | agents run without context; the tool says "unavailable"; retried after 60 s; `rag.unavailable` audited |
| models missing | indexing and retrieval | same as above; `rag-fetch-models` fixes it |
| ingest crashes mid-branch | nothing visible | the commit is recorded only at the end, so the next run redoes the same files |
| indexed commit vanished (force-push, re-clone) | nothing | that branch is fully re-indexed |
| index behind main | slightly stale answers | every hit shows its commit; agents are told to read the file before changing it |
| policy engine down (target) | retrieval | denied (fail closed), same fallback as "unavailable" |

## 8. Open items

1. **Knowledge API (phase 4D):** MCP streamable HTTP, the token check, and per-caller audit (section 3D).
2. **Policy engine:** the OPA decision call in front of the retriever (4.3).
3. **Identity:** OIDC token verification and agent tokens that carry `cell` and `change_id` (4.2).
4. **Vault:** split reader and writer roles, rotating credentials with reconnect on auth failure, and a GitHub App
   token for private repos (4.4).
5. **GitHub webhook:** re-index on push instead of polling. Gateway: cache eviction on `rag.index.changed`.
6. **Quality:** ~~drop boilerplate (`LICENSE`) from agent context~~ (done); ~~split identifiers for keyword search
   (A.6.2)~~ (done 2026-12-11); grow the golden set beyond 24 questions, with questions that name functions and classes,
   because the graph list is not empty for only 1 of the 24 (the OIDC question, where the right file was already
   first) and changes no rank (only 3 of the 7 repos are WEAVE cells, with 5 to 44 graph nodes each); decide on GPU re-ranking.
7. **One store for design docs (decision pending, with the `weave/knowledge` owner).** Today approved design docs
   have their own index (`weave/knowledge/index.py`: bge-small, BM25, MiniLM re-ranker, files on disk) behind
   `search_designs`. `rag-designs-sync` now also indexes them here (`weave/rag/designs.py`, same rule: latest
   approved commit, quarantine respected), without changing `search_designs`. Switch `search_designs` to this
   service only if it matches or beats `index.py` on the design-doc eval set (47 answerable + 14 unanswerable
   questions; not in the repo yet), including the "not covered" cut-off that `index.py` already has
   (`MIN_SCORE`). Until then, two things to align: the audit rule (`rag.retrieve` stores up to 300 characters of
   query text; `rag.search` stores only its sha256) and the query instruction.
8. **Measure end-to-end impact, not just retrieval.** `rag-eval` shows the right passage is found; it does not
   show that agents produce better changes. `python -m weave rag-ablation` runs the same specs with each knowledge
   source switched off (variants `full`, `no-code-rag`, `no-designs`, `no-graph-tools`, `none`), each in its own
   WEAVE_HOME and policy copy, through G1 and G2 and never past G3, and reports per variant: reached G3, escalations,
   rounds, cost, tokens and time (`weave/rag/ablation.py`). It uses real model calls, so without `--run` it only
   prints the plan. Needs more than the one demo spec, and `--repeats 3` or more, before drawing conclusions.

---

# Part 2. Reference

The history behind Part 1, kept as written at the time. Section numbers mentioned inside an appendix use that appendix's original numbering (for example, "section 13" there means Appendix C).

## Appendix A. Technology decisions and internals (decision record, 2026-12-02 to 12-09)

### A.3 Decisions (options with pros and cons; see the decision log for what is chosen)

Each decision lists the realistic options with pros and cons. "Leaning" is a suggestion to discuss, not a choice.
Sections 4 onwards are drafted with the leaning options so the rest of the plan is concrete; they change if a
different option is picked.

#### What should drive the choices

Answer these first; they decide most of the rest.

| Question | Why it matters |
|---|---|
| How much will we index? (one repo ~50k chunks, all product repos ~1–5M chunks?) | Small: almost any store works. Millions: needs a real ANN index and a server. |
| Who runs it? Laptop only, one shared team server, or a platform team (Kubernetes)? | Embedded stores are zero-ops but single-machine. Servers need backups, upgrades, monitoring. |
| Do we need exact keyword search too? (function names, error codes, config keys) | Embeddings alone miss exact identifiers. Some stores have good keyword search built in, some don't. |
| Must the index stay consistent with other metadata (commit SHA, access class, audit)? | Easier when vectors and metadata live in one transactional store. |
| Hard rule: code may not leave our network. | Rules out every hosted embedding / re-rank / vector-DB SaaS for restricted code. |
| GPU available? | Sets which embedding and re-rank model sizes are practical. |

#### D1. Vector database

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

#### D2. Embedding model

| Option | Pros | Cons |
|---|---|---|
| **Qwen3-Embedding-0.6B** | Strong on code and text, 32k-token input (whole functions fit), instruction-aware queries, size-flexible output (1024 → 512 dims), local, Apache-2.0. Named in the diagram. | ~0.6B params: slower than small models on CPU; first full index of a big repo wants a GPU. |
| **Qwen3-Embedding-4B / 8B** | Better quality than 0.6B. | Needs a GPU for indexing **and** for every query. |
| **bge-small-en-v1.5** (today) | Very fast, tiny, already in use. | 512-token limit cuts long functions; English-only; weak on code identifiers. |
| **bge-m3** | Multilingual, 8k input, dense + sparse output in one model (useful for hybrid). | Not code-specialised; ~0.6B, similar speed to Qwen3-0.6B. |
| **jina-embeddings-v2-base-code / nomic-embed-code** | Trained specifically for code search. | Weaker on design-doc prose; check licences (some are non-commercial or need attribution). |
| **Hosted APIs** (Voyage code, OpenAI, Cohere) | Top quality, no local compute. | Code leaves the network: breaks the hard rule for restricted code. Per-token cost; vendor lock-in. |

**Leaning:** Qwen3-Embedding-0.6B, confirmed by the eval in phase 2 against bge-m3 and one code-specific model.

#### D3. Model runtime ("transformer" layer)

| Option | Pros | Cons |
|---|---|---|
| **sentence-transformers** (on HF transformers + PyTorch) | One line to load embedders and cross-encoders; handles batching, normalisation, query prompts; supports almost every model. | PyTorch is a large install (~1–2 GB with CUDA). |
| **fastembed** (ONNX, today) | Light, fast on CPU, small install. | Limited model list; no Qwen3-Embedding or bge-reranker-v2-m3 support as far as we know (check current list). |
| **Raw HF transformers** | Full control. | We re-write pooling, batching, prompts ourselves. |
| **Text Embeddings Inference (TEI) server** | Fast, batched HTTP server; one GPU serves many clients; Python app stays light. | Another service to run (Docker). Overkill for one laptop. |
| **Ollama** | Easy local model serving. | Fewer embedding models, weak re-ranker support, less control. |

**Leaning:** sentence-transformers in-process to start; move to TEI if several machines share one GPU.

#### D4. Re-ranker

| Option | Pros | Cons |
|---|---|---|
| **No re-ranker** | Simplest, fastest. | Noticeably worse top results; no good "docs don't cover this" score. |
| **bge-reranker-v2-m3** | Multilingual, 8k input, works as a sentence-transformers CrossEncoder. | ~568M params: ~1–2 s for 40 candidates on CPU (to be measured). |
| **Qwen3-Reranker-0.6B** | Same family as the embedder, strong scores. | Not a standard cross-encoder; needs custom loading code. |
| **ms-marco-MiniLM** (today) | Small and fast. | Trained on English web search; weak on code. |
| **Hosted (Cohere Rerank)** | High quality. | Code leaves the network. |

**Leaning:** bge-reranker-v2-m3, with Qwen3-Reranker tested in the eval.

#### D5. Chunking

| Option | Pros | Cons |
|---|---|---|
| **Fixed windows** (N lines or tokens, overlap) | Trivial, any file type. | Cuts functions in half; hits often have no name or context. |
| **LangChain/LlamaIndex language splitters** | Ready-made, some language awareness. | Pulls in a framework; less control over boundaries and metadata. |
| **tree-sitter AST chunks** | One whole function/class per chunk, exact symbol and lines for citations, many languages, tolerates broken code. | We write the chunk rules per language (~200 lines); grammar packages to keep updated. |
| **Python `ast`** (today, for the code graph) | Built in. | Python only. |

**Leaning:** tree-sitter for code, existing section parser for design docs, fixed windows as the fallback for
other files (YAML, config).

#### D6. RAG framework or our own code

| Option | Pros | Cons |
|---|---|---|
| **LlamaIndex** (today) | Many integrations; fast to start; already in the repo. | Hides the SQL/queries we need to control (hybrid, access filters, SHA versioning). Large dependency tree, frequent breaking changes. |
| **LangChain** | Biggest ecosystem. | Same hiding problem, more abstraction layers, frequent API churn. |
| **Haystack** | Clean pipeline model, good for production RAG. | Another framework to learn; still abstracts the store. |
| **Own small package** (`weave/rag/`) | Every query is visible, testable and auditable; few dependencies. | ~600 lines to write and maintain ourselves. |

**Leaning:** own small package, because WEAVE's audit and access rules need to see every query.

#### D7. Keyword side of hybrid search (depends on D1)

| Option | Pros | Cons |
|---|---|---|
| **Store's built-in** (Postgres full-text, Qdrant sparse, Weaviate BM25) | No extra system. | Quality varies by store; Postgres FTS is not true BM25. |
| **Sparse vectors from the embedder** (bge-m3, SPLADE) | Learned keyword matching, same index. | Extra model output to store; weaker on rare identifiers than plain BM25. |
| **Separate BM25 engine** (OpenSearch, Tantivy) | Best keyword ranking. | Another system to run and keep in sync. |
| **None (vectors only)** | Simplest. | Misses exact identifiers and error codes. |

**Leaning:** the vector store's built-in keyword search, plus identifier splitting (camelCase / snake_case) at
ingest.

#### Decision log

| # | Decision | Chosen | By / date |
|---|---|---|---|
| D1 | Vector database | **PostgreSQL + pgvector** | Project owner, 2026-12-02 |
| D2 | Embedding model | **Qwen3-Embedding-0.6B** (1024 dims, local) | Project owner, 2026-12-02 |
| D3 | Model runtime | **sentence-transformers via LlamaIndex `HuggingFaceEmbedding`; `transformers` directly for the re-ranker; CUDA PyTorch on the laptop** (follows from D2, D4, D6) | Project owner, 2026-12-02 |
| D4 | Re-ranker | **Qwen3-Reranker-0.6B**, custom post-processor (section 6.1) | Project owner, 2026-12-02 |
| D5 | Chunking | **LlamaIndex `CodeSplitter` (tree-sitter)** for code, `SentenceSplitter` for docs and config | Project owner, 2026-12-02 |
| D6 | Framework vs own code | **LlamaIndex** (`PGVectorStore`, `IngestionPipeline`, `QueryFusionRetriever`) with a thin `weave/rag/` layer | Project owner, 2026-12-02 |
| D7 | Keyword search | **Postgres full-text (`simple` config) + reciprocal-rank fusion** (section 6.2). Revised 2026-12-11: full-text over identifiers split into words (`identifier_tsv`), replacing the plain-text column, and a code-graph list as a third ranked list | Project owner, 2026-12-02; revision by the knowledge-service workstream, measured in Appendix B |
| D8 | How colleagues access it | **Demo: the developer laptop serves the Knowledge API; Postgres stays private on the laptop** (section 13). A shared server comes later. | Project owner, 2026-12-02 |

---

### A.4 Database (D1 = PostgreSQL + pgvector, D6 = LlamaIndex)

With LlamaIndex chosen, **LlamaIndex's `PGVectorStore` creates and owns the chunk table**; we add a few small
tables of our own around it. One Postgres database, `weave_knowledge`.

| Table | Owner | Holds |
|---|---|---|
| `data_code_chunks` | LlamaIndex `PGVectorStore` | One row per chunk: `text`, `metadata_` (JSON), `node_id`, `embedding` (1024 dims), `text_search_tsv` (full-text, because `hybrid_search=True`), `identifier_tsv` (ours, migration 003: identifiers split into words, GIN index) |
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

### A.5 Code layout and main classes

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

### A.6 Retrieval pipeline, step by step

1. **Access filter first:** build LlamaIndex `MetadataFilters` from the `AccessContext` and request
   (`access_class != restricted` unless allowed, `repo in [...]`, `source`). They apply inside every list below, in
   the SQL of that list (`FilterBuilder.build()` for LlamaIndex's dense search, `FilterBuilder.sql()` for ours).
2. **Dense search:** `index.as_retriever(vector_store_query_mode="default", similarity_top_k=40)`. The query is
   embedded with the Qwen3 query instruction.
3. **Keyword search (D7):** our own query (`KeywordRetriever`, `VectorTable.search_keywords`) on `identifier_tsv`, a
   `tsvector` of the chunk's identifiers split into words, `ts_rank` (details in 6.2). It replaced LlamaIndex's
   sparse mode (`text_search_tsv`, plain `ts_rank`) on 2026-12-11 because it measured better (Appendix B).
3b. **Graph search:** `GraphRetriever`. Find the symbols the question names, look them up in the code graph of the
   WEAVE cell that owns the repo, and rank the chunks that define them first, then their 1-hop callers, tests and
   callees (`calls`, `tested_by`), then their import neighbours. Only for a cell's base branch, and only while the
   branch is indexed at the commit the graph was built at; otherwise the list is empty (`graph_signal.py`).
4. **Fuse:** weighted reciprocal-rank fusion of the three lists (`fusion.py`): score = sum of weight / (60 + rank).
   Weights default to 1 and live in `RetrievalSettings`. LlamaIndex's `QueryFusionRetriever` does not fit: in RRF mode
   it ignores weights and does not say which list found a node, and we need both (the audit event lists them).
5. **Re-rank:** `Qwen3Rerank` scores each (query, chunk) pair and returns a relevance between 0 and 1.
6. **Cut off** below the measured "not covered" threshold; keep the top `k` (default 8).
7. **Pack:** merge neighbouring hits from the same file, header `path:start-end @ commit_sha[:10] (symbol)`,
   stop at the token budget (default 6k), wrap in WEAVE's untrusted-data envelope (`agents.wrap`).
8. **Audit:** `audit.record(caller, "rag.search", ...)` with the query hash, hit paths and commit SHAs, and for each
   hit the lists that found it (`lists`, for example `["dense", "keyword", "graph"]`).

Starting numbers (40 / 40 / 8 / 6k) are guesses; the eval in phase 2 sets the real ones. The graph list holds at most
20 chunks (`graph_top_k`).

#### 6.1 The Qwen3 re-ranker (D4)

Qwen3-Reranker-0.6B is **not a standard cross-encoder**: it is a small language model that is asked "does this
document answer the query? yes/no", and the relevance is the probability of "yes". So LlamaIndex's
`SentenceTransformerRerank` cannot load it directly. Plan:

- Write `Qwen3Rerank(BaseNodePostprocessor)`, ~50 lines: load the official `Qwen/Qwen3-Reranker-0.6B` weights with
  `transformers`, build the prompt from the model card, read the "yes"/"no" token logits, score = P(yes).
- Use the **official weights only**, not community "converted" copies (supply-chain rule).
- Pin the `transformers` version that the model card names; test that scores for a known relevant / irrelevant pair
  come out high / low.
- A plus: the 0..1 score makes the "not covered" threshold easier to set than raw cross-encoder logits.

#### 6.2 Keyword search details (D7)

- `text_search_config="simple"`: no stemming and no stop-word removal, so `RestoreJob` and `restore_pvc` stay
  searchable as written.
- **Known gap, closed 2026-12-11:** `PGVectorStore` builds `text_search_tsv` from the chunk text only, so `restorePvc`
  is one token and a search for "restore pvc" did not match it by keyword. Now there is our own `tsvector` column,
  `identifier_tsv` (migration 003, GIN index), written by the ingestor with `to_tsvector('simple', ...)` over text we
  build in Python (`identifiers.py`): every identifier-like token in the path, the symbol and the chunk text as one
  lower-case word (`restorePvc` and `restore_pvc` both give `restorepvc`) followed by its parts (`restore`, `pvc`;
  camelCase, PascalCase, snake_case, kebab-case, acronyms such as `HTTPServer` and digits; parts of one character are
  dropped). The query is expanded the same way and searched as an OR. Chunks indexed before migration 003 get their
  words from `python -m weave rag-backfill-identifiers` (`rag-status` shows how many are missing).
- **Scoring is not BM25, on purpose.** Postgres has no inverse document frequency, and a new search engine was out of
  scope. Two measured choices stand in for it: question words (`what`, `is`, `the`, ...) are dropped from the query
  (without that the keyword list matched almost everything and recall@5 fell from 0.79 to 0.62), and the rank is plain
  `ts_rank`. `ts_rank_cd` (cover density, flags 0, 32 and 33) and length normalisation (flags 1 and 33) were never better
  and often one question worse (Appendix B). With 24 questions that is weak evidence; re-measure when the golden set grows.
- **Ties:** `ts_rank` often gives equal scores, and the plain sparse list broke them by physical row order, so rewriting
  rows (an UPDATE, a VACUUM FULL) moved recall by one question. Our query breaks ties on the row id.

---

### A.7 Ingestion, step by step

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
8. Update `index_state.indexed_sha`, then publish `rag.index.changed` on the WEAVE bus with the changed files.

**Model change:** index into a new table (for example `data_code_chunks_v2`) with the new model, run the eval, then
switch `settings.py`. Nothing goes down during the switch.

#### 7.1 Things to verify in phase 0–1 (LlamaIndex-specific)

| Check | Why |
|---|---|
| `CodeSplitter` chunk boundaries | It packs AST nodes up to a size limit; it is not strictly "one function per chunk". Check that functions are not cut mid-body too often. |
| Line numbers on chunks | Needed for citations. If not provided, `LineAndSymbol` computes them from character offsets. |
| tree-sitter grammar package | Recent LlamaIndex uses `tree-sitter-language-pack`; confirm our languages (Python, Go, TS, C#, C++) load. |
| ~~`PGVectorStore` options~~ | **Verified in phase 0** (see 7.2). |
| ~~Metadata filters in sparse mode~~ | **Verified in phase 0:** filters apply to both dense and full-text queries. |
| Version pinning | LlamaIndex packages change often: pin exact versions in `uv.lock`, upgrade deliberately. |

#### 7.2 Phase 0 results: verified facts about llama-index-vector-stores-postgres 0.10.0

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

## Appendix B. Build log: phases 1–3, ingestion and retrieval on RW-AMER-PROD-TEST (2026-12-09)


Input: the 7 repositories of the GitHub org `RW-AMER-PROD-TEST` (`rag_sources.toml`), every branch (31 in total),
cloned to `C:\weave-data\repos\rw`. Environment moved to `C:\weave-data\venv` (`UV_PROJECT_ENVIRONMENT`), CPU-only
PyTorch (decision 2026-12-09), `UV_LINK_MODE=copy` (uv hardlinks into the old OneDrive `.venv` failed).

#### Commands

```
uv run python -m weave rag-fetch-models          # once: pinned Qwen models -> C:\weave-data\models
uv run python -m weave rag-ingest                 # fetch + index every wanted branch (incremental after the first run)
uv run python -m weave rag-search "How is a payment charge validated?" [--repo X] [--branch Y] [--no-rerank] [--context]
uv run python -m weave rag-eval [--no-rerank]     # quality on tests/rag/golden_rw.toml
```
Agents: the read-only MCP server (`python -m weave mcp`) now has a `search_knowledge` tool.

#### Modules (`weave/rag/`)

| File | Job |
|---|---|
| `sources.py` | `rag_sources.toml`: repos, URLs, branch patterns |
| `gitsource.py` | `GitRepo`: clone, fetch/prune, branches, files at a commit, changes between commits (from git objects only) |
| `files.py` | `FileFilter`: policy deny/restricted, binary, size, UTF-8; strips the byte-order mark every RW file has |
| `chunking.py` | `Chunker` (CodeSplitter for code, heading sections for Markdown, line windows otherwise) + `SymbolIndex` (tree-sitter) |
| `models.py` | `ModelSpec`: Hugging Face repo pinned to a full commit, stored under `C:\weave-data\models` |
| `embeddings.py` | `Embedder` around LlamaIndex `HuggingFaceEmbedding`, with the query prompt passed explicitly |
| `embedding_cache.py` + migration 002 | `(sha256 of embedded text, model) -> vector`; identical text is embedded once |
| `ingestor.py` | `Ingestor.sync_repo / ingest_branch`: full or incremental per branch, removes vanished branches |
| `reranker.py` | `QwenReranker`: sentence-transformers CrossEncoder; score = sigmoid(log-odds yes/no) |
| `retriever.py` | `KnowledgeRetriever`: safe filters -> dense + keyword + graph lists -> weighted RRF -> re-rank -> top k, audited (lists per hit) |
| `identifiers.py`, `lists.py`, `fusion.py`, `graph_signal.py` (2026-12-11) | identifier splitting; the keyword (`identifier_tsv`) and graph lists; weighted RRF that remembers which list found a chunk; symbols in a query -> places in a cell's code graph |
| `packer.py` | `ContextPacker`: merge neighbouring hits, cite `repo@branch path:lines @ commit (symbol)`, token budget, untrusted envelope |
| `evaluation.py` | recall@1/@5, MRR@10, latency on a golden set |
| `service.py` | `KnowledgeService`: wires everything; models load lazily |

#### Verified facts that changed the design (each pinned by a test)

| Fact | What we did |
|---|---|
| `tree-sitter-language-pack` 2.x has no `get_parser()` (what CodeSplitter calls) and downloads grammars at run time | Pinned `<1.0` (0.13.0: grammars bundled, offline) |
| CodeSplitter ignores `chunk_lines`/overlap, strips chunks, returns no positions, raises only if the file *starts* unparseable, keeps a BOM | Line numbers located in order; fallback to line windows; BOM stripped in `FileFilter` |
| `HuggingFaceEmbedding` passes `prompts={"query": ""}`, which overrides Qwen3's own query prompt | The prompt is always passed explicitly |
| Qwen3-Reranker (pinned commit) ships a CrossEncoder config | No custom re-ranker code (plan 6.1 was written before this) |
| bfloat16 (the models' default) is 3–4x slower than float32 on this CPU, same scores | float32 by default |
| `QueryFusionRetriever` reads `Settings.llm` (OpenAI) unless given an LLM | `MockLLM`, `num_queries=1`, `use_async=False` |
| A file move changes the embedded text (the path is embedded with the chunk) | Moves re-embed; identical text on other branches/repos is reused |
| Markdown needs exact line numbers for citations | Split at headings by our own short code; long sections use `SentenceSplitter`, falling back to line windows if its output is not an exact substring of the file |
| LlamaIndex `IngestionPipeline` + docstore (plan section 7) would add little | Not used: our git SHA diff already decides what to re-index, and its cache hash includes all metadata (branch), so it could not reuse vectors across branches; our `embedding_cache` does |

#### Measured (laptop CPU, RW golden set: 24 questions, `tests/rag/golden_rw.toml`)

| Setup | recall@1 | recall@5 | MRR@10 | median latency |
|---|---|---|---|---|
| No re-ranker | 0.79 | 0.79–0.83 (two index builds) | 0.82 | 0.5–1.3 s |
| Re-ranker (top 20), code-specific instructions | 0.92 | 0.92 | 0.93 | ~24 s |
| **Re-ranker (top 20), official instructions (default)** | **0.96** | **0.96** | **0.965** | **~23 s** |

Ingestion: 31 branches, 273 chunks, 42 embeddings computed (the rest reused from the cache), 2 min 40 s including
model load and fetches; a rerun with no changes indexes nothing.

#### 2026-12-11: keyword search on split identifiers, and the code graph as a third list

Same 24 questions, same index (284 chunks, 32 branches), no re-ranker unless stated. Lists are dense (pgvector),
"plain keyword" (LlamaIndex sparse, `ts_rank` on the chunk text), "identifier keyword" (new: `identifier_tsv`, query
without question words) and graph. Fusion is RRF, k = 60, equal weights, top 20 fused.

| Setup | recall@1 | recall@5 | MRR@10 |
|---|---|---|---|
| Baseline: dense + plain keyword, first run (before any change) | 0.79 | 0.83 | 0.814 |
| Baseline again, same code, after the backfill rewrote the rows | 0.75 | 0.79 | 0.796 |
| Dense only | 0.83 | 0.83 | 0.847 |
| Plain keyword only | 0.42 | 0.46 | 0.427 |
| Dense + plain + identifier keyword, query keeps question words | 0.58 | 0.62 | 0.603 |
| Dense + plain + identifier keyword | 0.79 | 0.79 | 0.824 |
| Dense + identifier keyword, `ts_rank_cd` flags 32 | 0.75 | 0.88 | 0.809 |
| Dense + identifier keyword, `ts_rank` flags 1 (length normalised) | 0.79 | 0.88 | 0.828 |
| Dense + identifier keyword, `ts_rank` flags 0 | 0.79 | 0.92 | 0.854 |
| Dense + plain keyword + graph | 0.75 | 0.79 | 0.796 |
| Dense + identifier keyword + graph | 0.79 | 0.92 | 0.854 |
| Dense + plain + identifier keyword + graph | 0.79 | 0.79 | 0.824 |
| **Default now: dense + identifier keyword + graph, `rag-eval --no-rerank` (final code and backfill)** | **0.79** | **0.92** | **0.868** |
| Default now with the re-ranker (top 20), `rag-eval` | 0.92 | 0.96 | 0.944 |

What this shows:
- **The first identifier list made things worse (0.79 to 0.62 at recall@5).** With `simple` config and an OR query,
  words like `what`, `is` and `the` match nearly every chunk, and `ts_rank` has no inverse document frequency to
  discount them. Dropping question words from the query (`identifiers.STOPWORDS`) fixed it.
- **The identifier list is better than the plain keyword list, not just an addition to it.** Next to the plain
  list the gain is small (0.79 / 0.79 / 0.824); replacing it gives 0.92 at recall@5. So the plain list is no longer
  queried (`text_search_tsv` stays in the table, because LlamaIndex creates it).
- **Rank function:** plain `ts_rank` was best or tied; cover density (`ts_rank_cd`) and length normalisation did not
  help. The differences are one question, so this is a weak preference, not a finding.
- **The first baseline moved by one question after an UPDATE** (0.83 to 0.79 at recall@5, same code, same data):
  the plain list broke `ts_rank` ties by physical row order. Compare variants only within one run of one index state.
- **The graph list changed no rank on this set.** It returned chunks for 1 of the 24 questions (the OIDC question; it
  found `app/oidc.py`, which dense search already ranked first). Only 3 of the 7 repos are cells, with 5 to 44 graph
  nodes, and almost no question names a function. It is on by default because it never lowered recall and the unit tests
  show it ranks the defining chunk and then a caller first for a question that names a symbol. Measure it again on
  questions that name symbols.
- **With the re-ranker, recall@5 is the same (0.96) but recall@1 fell from 0.96 to 0.92 and MRR@10 from 0.965 to
  0.944**: one question moved from rank 1 to a lower rank. The re-ranker sees the top 20 of the fused list, and the keyword
  list now fills it differently. Within noise for 24 questions; check it again on a larger golden set. The one miss
  at recall@5 is "When does the nightly warehouse DAG run?".
- Not adopted: a higher dense weight (2:1 gave 0.88 / 0.92 / 0.908) and a smaller RRF k (k = 10 gave 0.83 / 0.96 /
  0.880). Both were tried on the same 24 questions they would be tuned on, and differ from the default by one or two
  questions. Revisit with a bigger golden set.
- Rows 2 to 12 were computed offline from lists captured once per question (the numbers are exact, the fusion is
  the same code); the last two rows are the real `rag-eval` commands. The offline default (0.854 MRR) and the command
  (0.868) differ because the offline lists were captured before identifiers with non-ASCII letters were kept whole
  and the index was backfilled again. Median latency was 5.9 s per query during these runs, but the laptop was busy
  with other jobs, so latency is not comparable with the rows above.

#### 2026-12-11: RW-WEAVE-PROD-TEST repos, and an identifier list

`rag_sources.toml` now also indexes `weave-auth-service` and `weave-data-pipeline`, the RW-WEAVE-PROD-TEST copies
with real code, tests and docs. The new golden set `tests/rag/golden_rw_weave.toml` has 30 questions in three
kinds: 12 plain English, 10 identifiers written as words ("issue access token"), 8 exact identifiers
(`AUTH_MAX_LOGIN_ATTEMPTS`, `parse_row`).

Both orgs hold the same two repos, so an unscoped search often returns the other org's identical file, which the
golden set counts as a miss. Agents search inside their cell's repo, so the **scoped** rows (search limited to the
question's repo) are the ones that matter. No re-ranker; laptop CPU.

| Setup | RW-WEAVE (30) R@1 / R@5 / MRR, scoped | RW-AMER (24) R@1 / R@5 / MRR, scoped |
|---|---|---|
| Before (main: dense + plain full text) | 0.43 / 0.93 / 0.636 | 0.71 / 0.88 / 0.776 |
| Split-identifier keyword + graph | 0.53 / 0.87 / 0.700 | 0.79 / 0.92 / 0.861 |
| **+ identifier list (default, weight 1)** | **0.53 / 0.90 / 0.707** | **0.75 / 0.92 / 0.840** |
| + identifier list, weight 2 | 0.57 / 0.90 / 0.718 | 0.75 / 0.92 / 0.830 |

Unscoped, the old search falls to 0.58 recall@5 on RW-AMER once the RW-WEAVE copies are indexed; the new one keeps
0.88.

- **Identifier list.** The split-identifier keyword list found `app/config.py` for `AUTH_MAX_LOGIN_ATTEMPTS`, but
  equal-weight fusion let `docs/DESIGN.md`, which repeats "auth" and "login", outrank it. The fourth list holds the
  chunks that contain a compound identifier from the query as a whole word (`authmaxloginattempts`). It is empty for
  plain-English queries. On the exact-identifier questions it lifts scoped recall@5 from 0.88 to 1.00.
- **Cost.** One RW-AMER question loses first place: "TypeScript" counts as a compound identifier, so the list fires
  for a question that was really plain English. Over both sets, weight 1 gives one more question in the top 5 and a
  near-identical MRR; weight 2 changes nothing material. Weight 1 is the default.
- Still missed (scoped): "How are passwords hashed before they are stored?", "How long is an access token valid by
  default?" and "Why can a load be re-run for the same day without duplicates?". The answer words ("scrypt", "900",
  "replace everything loaded") are not in the questions; the re-ranker is the tool for these.

#### Open points

- **Re-ranking on CPU costs ~23 s per query.** Options: re-rank fewer candidates, shorten documents for the
  re-ranker, run it on the laptop GPU (CUDA build), or skip re-ranking for interactive agents and keep it for
  batch/eval. Decision needed.
- 24 golden questions is small: one question moves recall by ~4 points. Grow the set with the product team.
- `pd-compare-lab` changes on GitHub (description "mutate1", README "seed"): use it to test incremental re-indexing.

---

## Appendix C. Laptop demo of the Knowledge API (design for phase 4D, not built)


A temporary setup so 2–3 colleagues can try the RAG search from their own machines. Not the long-term home.

#### Hardware (measured 2026-12-02)

| Part | Value | Consequence |
|---|---|---|
| GPU | NVIDIA RTX 1000 Ada laptop, 6 GB VRAM, CUDA driver installed | Qwen3-Embedding-0.6B (~1.2 GB) + bge-reranker-v2-m3 (~1.1 GB) fit together. 4B/8B embedders do not fit unless quantised. |
| CPU | Intel Core Ultra 7 165H, 16 cores / 22 threads | Fine fallback for queries. |
| RAM / disk | 64 GB / ~1.4 TB free | No limits for the demo. |
| Docker | Docker Desktop installed (WSL2) | Start it before running Postgres. |

#### Shape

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

#### Rules for the demo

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

#### What a colleague does

```
claude mcp add --transport http weave-knowledge https://<laptop-hostname>:8443/mcp \
  --header "Authorization: Bearer <their-token>"
```

They need no Postgres, Python, models or GPU.

#### Known limits

- Works only while the laptop is on, awake and on the corporate network. Disable sleep during demo sessions.
- Corporate VPNs often block laptop-to-laptop traffic. **Test reachability first** from one colleague's machine
  (`Test-NetConnection <laptop-hostname> -Port 8443`) before building the rest of the demo plumbing.
- One GPU, one process: fine for a few people, not for a team.

#### Code changes needed (phase 4D)

1. `mcp_server.py`: add the streamable HTTP transport next to stdio, with a token check on every request.
2. A small token store (create / list / revoke) and `rag.search` audit events carrying the token name.
3. A `python -m weave serve --demo --port 8443 --cert ... --key ...` command that refuses to start if Postgres is not
   bound to localhost or if any indexed chunk is restricted.

#### Ending the demo

Delete the firewall rule and revoke all tokens. Moving to a shared server later reuses the same API and database
schema: only the host changes (option 2 in the sharing discussion: the laptop indexes on its GPU, the server serves).

---

## Appendix D. Build log: integration into WEAVE (2026-12-10)


The knowledge service now feeds the orchestration cell where the architecture diagram puts it. One module,
`weave/rag/integration.py` (`WeaveKnowledge`, one per process), is the only way WEAVE code reaches it.

| Diagram box | What happens now | Code |
|---|---|---|
| Every agent step → Context (RAG via MCP) | Before its first model call, each agent gets up to ~1500 tokens of cited passages retrieved for its own task: Planner/Validator by the CIS requirements, Development by its task title, requirements and files, Review by the changed files. Gated by the same policy decision as the tool, so the Test agent (not allowed) gets none. Wrapped as untrusted data. | `agents.run_agent(context_query=...)` (both runtimes, classic and deep), `orchestrator._query`, `graph/change_graph.py` |
| Tools via MCP | New tool `search_knowledge(query, repo="", branch="")` for Planner, Development, Review and Validator (L0, read-only; Test, Spec Analyst and Broadcast do not get it). Own repo on its base branch by default; any other indexed repo on its `main` or a named branch. Policy-checked and audited like every tool. | `agents._execute`, `policy.toml`, `graph/deep_agent.py` (`SearchKnowledgeArgs`) |
| Intake → Grounding | Related code and docs are attached to the CIS (`knowledge`) and shown at G1 next to the graph impact set. | `intake._knowledge`, `console._cis_html` |
| Merge webhook → re-index changed files | After a G3 merge (background thread) and in the main-branch watcher, the cell's base branch is re-indexed incrementally from the **cell's own clone**, so the vector index and the code graph describe the same commit. `rag-ingest` leaves that branch to the clone and indexes the rest from GitHub. | `orchestrator.approve_g3`, `watch_knowledge`, `cli.ingest` |
| Knowledge MCP server (access filter, citations) | Unchanged for external clients (`search_knowledge` MCP tool, with re-ranking). Agents use the same service in-process. | `mcp_server.py` |

Rules:
- **Audit:** every agent search is audited as `rag.search` (query sha256, hits, scores, ranks) and `rag.packed` (what the model was given) with the change id and `agent:run`; see section 4.5.
- **Path policy:** hits go through WEAVE's path policy again (`policy.hidden`), even though restricted files are never indexed.
- **No re-ranking for agents:** fusion only, about 1.5 s per query (re-ranking is about 23 s on CPU).
- **Fails soft:** with no Postgres or no models, agents get no context block and the tool answers "unavailable". WEAVE retries after `RAG_RETRY_S` (60 s) and records `rag.unavailable`. `WEAVE_RAG=0` turns it off, and the WEAVE test suite runs that way.

Robustness fix found while integrating:
- If the previously indexed commit no longer exists (force-push upstream, or a re-cloned cell repo), `git diff` used to fail and the branch could not be ingested.
- The ingestor now does a full re-index of that branch instead (`GitRepo.has_commit`).

Verified (tests/rag/test_integration.py, real Postgres and git, fake embedder):
- Context is scoped, cited and wrapped.
- Policy-hidden paths are filtered out.
- The tool and the Context step are allowed for Planner, Development, Review and Validator, denied to Test and the Spec Analyst, and stopped by the kill switch; each denial is audited.
- Bad filters are rejected, and an unavailable service is retried only after the wait.
- `run_agent` puts the context in front of the task.
- Local merges are re-indexed incrementally.

Live check on the real index (local setup with an `auth-service` cell pointing at the RW repo; the demo cells in
`cells.toml` are not changed by this work):
- The planner query for `oidc-discovery-endpoints.md` returns `auth-service@main app/oidc.py (discovery_document)` first, in 1.6 s.
- A Development cross-repo search finds `payments-api` `Charge.Valid`.

Open points:
- **Boilerplate in the context (fixed).** `LICENSE` text filled the rest of the context block. `FileFilter` now skips
  `LICENSE`/`LICENCE`/`COPYING`/`NOTICE` files (reason "license boilerplate"). An existing index keeps its old
  licence chunks until that branch is fully re-indexed. Still open: retrieve fewer passages when the scores fall off.
- **Not built:**
  - the gateway's semantic cache (so there is nothing for `rag.index.changed` to evict yet);
  - the Knowledge Curator / learning loop (`rag-eval` on the golden set is the eval gate to build on).
