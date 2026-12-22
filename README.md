# WEAVE: Workload Engineering with AI-Validated Execution (hackathon build)

Developers: read [PLAN.md](PLAN.md) first. It explains every component, why it was built that way, what is done and what is missing.

A governed, per-workload AI orchestration layer. An engineer writes a change spec. WEAVE turns it into a
reviewed, tested, policy-checked pull request. Humans approve at every gate, and every AI decision is audited.

```
spec (.md/.docx/.pdf/.txt or pasted Jira/Confluence text)
  -> Spec Analyst (quarantined, no tools) -> Change Intent Spec ......... G1: engineer signs (frozen, hashed)
  -> Planner -> task DAG + interface contracts .......................... G2: engineer approves plan
  -> Development || Test (parallel, own git worktree, write scopes)
  -> deterministic checks (tests, secret scan, write scope, dependency files) - fail fast, no LLM tokens
  -> Code Review || Requirements Validator (traceability matrix, verdict per requirement) || Security Audit
       blocking finding -> back to Development (max 3 rounds) -> else escalate to a human
  -> G3: cells on GitHub (a `url`): WEAVE opens a pull request, and the approval and merge are the PR review on GitHub
       cells with no url: human approves -> merge with WEAVE-Change / WEAVE-CIS / Approved-by trailers
  -> code graph rebuilt after the merge
```

Low-risk changes take the fast lane: G1 and G2 become one approval.

## Run it on the RW-WEAVE-PROD-TEST repos

```powershell
.\scripts\run-weave.ps1 -All     # first time, everything: setup + RAG index + OPA, then the console opens in your browser
.\scripts\run-weave.ps1 -Setup   # first time without OPA: sandbox images, models, clone cells, code graphs, design docs, RAG index
.\scripts\run-weave.ps1          # every day: Postgres, migrations, health check, console
.\scripts\run-weave.ps1 -Check   # start the services and run the health check only
.\scripts\run-weave.ps1 -Stop    # stop Postgres and OPA (data is kept)
```

The script checks tools, disk and whether you are behind `main`, starts Postgres (and OPA with `-Opa`), runs a health
check (`rag-status` and the audit-chain `verify`), then starts the console and opens its one-time login link. Add
`-NoBrowser` to print the link instead. `-K8s -User <name>` builds the image and adds a Kubernetes tenant through
`deploy\tenant.ps1` (it asks before touching the cluster; that tenant has no RAG database).

It uses the live cells in `cells.rw-weave.toml` (`WEAVE_CELLS`); `-Ingest` re-indexes the repos first and `-Opa`
switches to the OPA policy engine. A cell whose tests need packages gets its own sandbox image
(`sandbox/Dockerfile.requirements`), because the sandbox has no network at run time. G3 for these cells is the pull
request review on GitHub.

## Run it on Kubernetes, one WEAVE per user (pick the user on a web page)

```powershell
.\scripts\weave-up.ps1                              # first run builds everything; later runs just open the page
.\scripts\weave-up.ps1 -Users github,rapid-workload # which users to make sure exist (default: github, rapid-workload, azure-workload)
.\scripts\weave-up.ps1 -Rebuild                     # rebuild weave:dev and reload it into the cluster
```

One command does all of this, and it is safe to repeat (finished steps are skipped):

1. Checks Docker, kubectl, Helm, kind and a working Python 3.9+ (the Microsoft Store `python` stub does not count).
2. Builds `weave:dev` and `weave-sandbox:py312` if they are missing.
3. Creates a local kind cluster (`kind-weave`), loads the images into it and switches kubectl to it. It never uses
   another context, so it cannot touch a shared cluster.
4. Adds each missing user with `deploy\tenant.ps1 add` (the demo model: scripted, no credentials, no cost).
5. Starts the user page at http://127.0.0.1:8770 (`-Port` changes it, `-NoBrowser` stops it opening).

On the page, each user is a card. Click **Open** and you land in that user's WEAVE, already signed in. **Add user**
creates another one. Each user is a separate namespace (`weave-u-<user>`) with its own data, audit keys and approvals.

Good to know:
- Open restarts that user's pod, because a sign-in link works once. A change in progress resumes after the restart.
- Keep the window open: the page holds the port-forwards to the users you opened.
- The page listens on 127.0.0.1 only, checks the Host header and uses a CSRF token. There are no accounts: whoever
  reaches the page can open any user. Real sign-in (OIDC/SSO) is not built.
- These users have the demo cell only and no RAG database. For RAG use `run-weave.ps1` above.
- The pieces: `deploy/launcher.py` (the page), `deploy/tenant.ps1` (add, list, login, suspend, resume, remove),
  `deploy/helm/weave-tenant/` (the chart), `deploy/gvisor/` (optional gVisor sandboxes on Rancher Desktop).

## Run the demo

```powershell
uv sync
docker build -t weave-sandbox:py312 sandbox/   # once: the container that runs agent-written code (checks, tests)
uv run python -m weave demo-init       # demo Kubernetes repo in C:\weave-data\repos\k8s-restore + code graph
uv run python -m weave web             # open the printed URL once (single use; it sets your session cookie)
```

In the console, upload `demo/specs/pvc-single-restore.md` (the design doc's example: restore one PVC by snapshot
ID). Then follow the gates, and watch `/live` while agents work. To demo the guardrails, upload
`demo/specs/injected-spec.md`. It contains a prompt-injection attempt, which the input guardrail and the quarantined
extractor both flag on the G1 page. (It still classes as high risk: `restore_all` is called by the public REST v1
file, so no fast lane.)

Model backend (picked automatically, override with `WEAVE_BACKEND`):
- `claude-cli`: runs `claude -p` with **all tools disabled** in an empty temp directory, so it uses your
  Claude Code login and needs no API key. Default when `ANTHROPIC_API_KEY` is unset.
- `anthropic`: the Anthropic SDK (`ANTHROPIC_API_KEY` or an `ant auth login` profile), with refusal fallback.

Agent loop (`WEAVE_AGENT_RUNTIME`):
- `classic`: the JSON action loop in `weave/graph/agent_graph.py`. Works with either backend.
- `deep` (default): a [Deep Agents](https://docs.langchain.com/oss/python/deepagents/overview) loop in
  `weave/graph/deep_agent.py`, with context summarization, a read-only research sub-agent, and Pydantic-validated
  reports (`weave/cell/reports.py`). Runs on either backend:
  - `anthropic`: native tool calls and prompt caching. Needs an API key.
  - `claude-cli`: no API key, uses your Claude Code login. `claude -p` runs with Claude Code's own tools turned
    off, so the gateway describes WEAVE's tools in the prompt and the model replies with JSON tool calls, which are
    checked and retried up to 3 times. Slower (one process per step) and without prompt caching.

  Governance is unchanged: every model call goes through the gateway and every file tool through the policy engine.

  `WEAVE_BACKEND=demo` (the scripted model, no credentials) has no tool calling, so it defaults to `classic`.

Tiers (from the design doc): small `claude-haiku-5-5`, default `claude-sonnet-5-5`, high `claude-opus-5-5`
(planning for critical-risk changes).

Tests (no model calls; a scripted model drives changes through every gate):

```powershell
uv run python -m pytest tests -q
```

- `test_e2e.py`: a full change through G1, G2 and G3 with a review loop, a policy denial, a merge, CDC and broadcast.
- `test_adversarial.py`: attacks on WEAVE itself: console auth, CSRF and XSS, about 30 path-bypass variants,
  symlinks, hostile model output, secret leaks, budget, pause and kill, double gates, concurrent changes.
- `test_regressions.py`: one test per issue found in the independent security and correctness reviews,
  including a hostile test file that tries to escape the Docker sandbox.

Maintenance: `python -m weave verify` (audit chain plus doc histories), `python -m weave prune --days 30`
(events, traces and overlay graphs of finished changes; the audit chain is never pruned).

## Run it on Kubernetes: one namespace per user

Each user (tenant) gets their own namespace `weave-u-<user>` with their own WEAVE console, data, audit chain and
model credential. Agent-written code runs in throwaway sandbox pods with no network, under gVisor where available.
Tested on Rancher Desktop (k3s); the same Helm chart (`deploy/helm/weave-tenant`) targets GKE Sandbox.

### One-time setup (Rancher Desktop)

1. Rancher Desktop with Kubernetes enabled and the **containerd** engine (Preferences > Container Engine, or
   `rdctl set --container-engine.name=containerd`). `kubectl` and `helm` on PATH.
2. Build the two images into the cluster's image store:

   ```powershell
   rdctl shell sudo nerdctl --namespace k8s.io build -t weave-sandbox:py312 sandbox/
   rdctl shell sudo nerdctl --namespace k8s.io build -t weave:dev .
   ```

   | Image | Runs | Contains |
   |---|---|---|
   | `weave:dev` | the WEAVE console, orchestrator and agents (trusted), one long-lived pod per tenant | WEAVE, its libraries and models, git, kubectl, Claude Code. One image for every model backend |
   | `weave-sandbox:py312` | agent-written code: checks and tests (untrusted), one throwaway pod per check | Python and pytest only. No WEAVE, no credentials, no network |

   Rebuild `weave:dev` after changing WEAVE's code, then restart a tenant (`login` does that) to pick it up.
3. Add gVisor, so sandbox pods run in a user-space kernel instead of the node's (optional, recommended):

   ```powershell
   .\deploy\gvisor\setup-rancher.ps1   # pinned, checksum-verified; survives Rancher restarts; ends with a test pod
   ```

### Add users

```powershell
.\deploy\tenant.ps1 add alice                         # demo model: scripted, no credentials, no cost
.\deploy\tenant.ps1 add bob -Backend claude-cli       # a real model through a Claude Code token (below)
.\deploy\tenant.ps1 list                              # state, backend, sandbox runtime (gvisor or default)
```

New tenants use gVisor automatically when the cluster has it (`-SandboxRuntime none` turns it off).

### Sign in

```powershell
.\deploy\tenant.ps1 login alice
```

This restarts alice's WEAVE for a fresh sign-in link, forwards a free local port (18765 and up) to her console and
opens the browser. Click **Sign in**: the link works once, and the session cookie is per tenant, so several users
can be signed in in one browser. The header shows **Signed in as alice**, and gate approvals and the audit trail use
that name. Keep the window open while you work (Ctrl+C stops the port-forward); run `login` again for a new link.
`-NoBrowser` only prints the link, and `-Port 18800` picks the local port.

### Use a Claude Code token (no API key needed)

1. On your machine, once: `claude setup-token`. It prints a long-lived token for your Claude subscription.
2. Give it to a tenant, and paste it when asked (the input is hidden):

   ```powershell
   .\deploy\tenant.ps1 add bob -Backend claude-cli
   ```

   If `CLAUDE_CODE_OAUTH_TOKEN` is already set in your shell's environment, `tenant.ps1` uses it instead of asking.
   Never put the token itself into a command: PowerShell keeps a history of what you type.
3. Replace it later (for example after revoking it): `.\deploy\tenant.ps1 set-credential bob`.
   With `-Backend anthropic` the same commands take an `ANTHROPIC_API_KEY` instead.

Where the token goes: `tenant.ps1` sends it to kubectl on stdin, which stores it as the Secret `weave-model` in that
tenant's namespace only. The pod gets it as the environment variable `CLAUDE_CODE_OAUTH_TOKEN`. It is never in the
image, on a command line or in Helm's release history, and neither other tenants nor WEAVE's own service account can
read it. A subscription token is personal: use it for your own tenant, not one shared with other people.

### Test it

1. **A change through every gate.** Sign in to a tenant, upload `demo/specs/pvc-single-restore.md`, approve G1 and
   G2. With the demo model the change goes through one review round (the scripted reviewer sends it back once) and
   reaches G3. The demo also tries a write outside its scope (`tests/sneaky.py`), which the policy engine denies.
   The demo repo keeps what you merge at G3, so running the same spec again in that tenant escalates (nothing new to
   test); add a fresh tenant for a clean run.
2. **Watch the sandboxes** while the change runs. Each check is a throwaway pod; `gvisor` in RUNTIME means it ran
   in the gVisor kernel:

   ```powershell
   kubectl get pods -A -l weave.io/role=sandbox -w -o custom-columns=NAMESPACE:.metadata.namespace,POD:.metadata.name,RUNTIME:.spec.runtimeClassName
   ```
3. **Isolation.** With two or more tenants:

   ```powershell
   .\deploy\verify-isolation.ps1      # PASS / FAIL per check, exit code 1 on any failure
   ```

   It checks, for every tenant and every pair of tenants: Pod Security "restricted", the network policies,
   WEAVE's RBAC (sandbox pods only; no secrets, no policy or role changes, nothing cluster-wide), that a privileged
   pod is rejected, console egress (HTTPS only), that a sandbox pod reaches nothing and runs in the gVisor kernel, no
   access to another tenant's pods, volumes or console, and a separate audit key per tenant. `-Tenants alice,bob`,
   `-SkipInternet` and `-SkipSandbox` narrow it.

### Manage tenants

```powershell
.\deploy\tenant.ps1 suspend alice             # scale to zero, data kept
.\deploy\tenant.ps1 resume alice
.\deploy\tenant.ps1 remove alice              # uninstall WEAVE, keep the namespace, data and audit keys
.\deploy\tenant.ps1 remove alice -DeleteData  # delete everything; asks you to type the user name first
```

Troubleshooting: `kubectl -n weave-u-<user> logs weave-0 -c weave` (console log),
`kubectl -n weave-u-<user> get pods,pvc` and `.\deploy\tenant.ps1 list`. A "Bad or already used login link" means
the link was used (or the pod restarted); run `login` again.

## Map to the design doc

| Design doc | Where |
|---|---|
| Intake, CIS, sentence anchors, grounding, blast radius, risk class | `weave/cell/intake.py` |
| Policy engine (deny by default, autonomy L0-L5, write scope, data class, kill switch) | `policy.toml`, `weave/control/policy.py` |
| AI gateway (budget, pause/kill, secret and PII redaction, injection flags, grounding and scope checks, tier router, traces) | `weave/control/gateway.py`, `guards.py`, `router.py` |
| Tamper-evident audit (hash chain, every tool call logged *before* it runs) | `weave/control/audit.py`, `/audit` |
| Cells (workload x platform: repo, scopes, checks, max autonomy) | `cells.toml`, `weave/cell/cells.py` |
| Orchestrator + Planner, gates G1-G3, review loop, escalation, retry | `weave/cell/orchestrator.py` |
| Agents: Spec Analyst, Planner, Development, Test, Code Review, Validator, Security Audit | `weave/cell/agents.py` |
| Shared decision log + broadcast conflict check, contract-first planning | `weave/cell/decisions.py` |
| Workspace isolation (git worktree per change), sandboxed checks, write leases | `weave/cell/workspace.py`, `agents.py` |
| Knowledge: AST code graph (commit-pinned) | `weave/knowledge/codegraph.py`, `/graph` |
| Knowledge: hybrid RAG over design docs (BM25 + vectors + rerank, git-style history) | `weave/knowledge/*` (former AIfluence), `/kb` |
| MCP for developers (read-only: design search, code graph) | `weave/mcp_server.py` (`python -m weave mcp`) |
| Admin console: live view, pause/resume/kill, global kill switch, traces, policy view | `weave/console.py` |
| Live agents (model, level, step, tokens, current action), run timelines, CDC stream | `weave/live_pages.py`, `/live`, `/run/<id>` |
| Event bus / CDC of every agent action, `kg.node.changed` | `weave/control/bus.py`, `/api/events` |
| Broadcast agent: subscriptions, context refresh + ack, rules + Haiku conflict judge | `weave/cell/broadcast.py`, `decisions.py` |
| Branch overlay graph per change, graph watcher on main | `codegraph.build_overlay`, `orchestrator.watch_knowledge` |

## Where the human is

Agents can only *stop* at a gate. Only a human, clicking in the console, can pass it:

| Gate | You decide | Agents cannot |
|---|---|---|
| G1 sign the spec | Sign the CIS (freezes scope), lower the autonomy ceiling, or answer questions and redraft | start planning or building |
| G2 approve the plan | Approve the task DAG and contracts, or send it back with feedback (the Planner revises that plan, keeping all earlier feedback), or edit the tasks and contracts yourself | write code |
| G3 approve the PR | For repos on GitHub, G3 is the GitHub PR review: WEAVE opens the PR when the checks and reviewers pass, and approving and merging happen there (a review asking for changes starts a new round). For cells without a `url`: approve and merge in the console, or request changes | merge |
| Escalation | Retry, request changes, or reject when agents stop (3 failed rounds, budget, errors) | continue on their own |
| Any time | Pause, kill, retry one change; global kill switch | override any of these |

The console shows this everywhere. The header always counts what is waiting for you, the dashboard starts with
"Waiting for you", each change has a highlighted "YOUR DECISION" panel and a "Human decisions" record, and the
audit trail marks every line as HUMAN, AGENT or SYSTEM (filter: "Human decisions").

## How it works

**Models.** Frontier tier `claude-sonnet-5-5` (all LLM agents), high tier `claude-opus-5-5` (planning for critical
risk), small tier `claude-haiku-5-5` (the Broadcast conflict judge). There is no self-hosted SLM in v1, which matches
the design doc's pilot: the small-model tier is Haiku and self-hosted Qwen comes in Phase 3. Design-doc search uses
local `bge-small-en-v1.5` embeddings plus a `ms-marco-MiniLM-L-12` cross-encoder (fastembed, offline).

**Knowledge graph.** `weave/knowledge/codegraph.py`: nodes (file, module, class, function, method, test) and edges
(defines, imports, calls, tested_by, module_of), each stamped with a commit SHA and a content signature. It is kept
current in three ways. A watcher rebuilds when main moves (every 15 s). A rebuild runs on every G3 merge. A
per-change overlay graph is rebuilt from the worktree after every agent write. Each rebuild diffs signatures and
publishes `kg.node.changed` (added/modified/removed nodes plus the files of 1-hop callers) on the event bus.

**CDC.** Every audited action is also published to the event bus (`weave/control/bus.py`, `events` table):
agent.spawn/finish, tool.call, policy.deny, model.call, decision.*, kg.node.changed, broadcast.*, gate.*,
change.status. Read it at `/live` or by cursor at `/api/events?after=<seq>&topic=<prefix>&change=<id>`.

**Broadcast agent** (`weave/cell/broadcast.py`). Every agent run subscribes to its task files and every file it
reads or writes. On `decision.committed` or `kg.node.changed`, matching runs get an inbox notice. The runtime
prepends it as a CONTEXT REFRESH before the run's next model call and logs `broadcast.ack` after the reply.
Decision conflicts: rules first (same type plus overlapping scope); only then a Haiku judge decides. It fails
closed, and a rejected proposal goes to a human.

**Requirements Validator.** The deterministic part is the traceability matrix (requirement -> changed code files
from plan and handoffs, and tests that name the requirement id), check results, and files outside the CIS impact
set. The LLM part is a verdict per requirement (met/partial/not_met/unverifiable) with evidence. A must-have that
is not met, or that has no test, blocks G3. Verdicts are never cached.

**Security Audit.** A read-only (L1) LLM agent that runs in parallel with Code Review and the Validator once the
deterministic checks pass. It audits the diff for injection, authorization gaps, secrets, unsafe deserialization,
path traversal, SSRF, weak crypto and risky dependencies, and reports each finding with file:line, a CWE id and a
severity. A critical or high finding blocks G3 and goes back to Development and Test as feedback for the next round.

**Guardrails.** Input: secrets redacted before any model call (AWS, GitHub, Slack, private keys, credential-like
values) and PII (emails, phones, cards, SSN, Aadhaar, PAN, IBAN) and injection patterns flagged; the spec goes to a quarantined extractor with no tools, wrapped as
untrusted data; every CIS field must cite a real sentence id or it is marked untraced. Tool results are wrapped
as untrusted data. Output: secrets redacted from completions, JSON schema checked with a feedback retry (max 3),
and the finish report must carry required keys. Actions: the policy engine decides every tool call.

**Deterministic checks** (`step_checking`). The cell's check commands (pytest for the demo) run in the worktree
with a stripped environment, then a secret scan of added lines, a write-scope check of every changed file, a
dependency-file block, and an empty-change check. Any failure goes straight back to Development with the output,
and no LLM review tokens are spent.

**AI gateway** (`weave/control/gateway.py`). One `call()` for every model call: kill/pause wait, budget check,
secret and PII redaction, tier routing, backend call, output redaction, then a trace row (full prompt and
completion) plus a `model.call` audit event (prompt SHA-256, tokens, cost, guardrail verdicts, run id). JSON calls
also check that findings point at real files and lines (ungrounded ones are marked, never hidden) and that writer
reports stay in scope, and a router starts on the cheapest tier (`[router]` in `policy.toml`) and escalates to a
stronger model on repeated schema failure, refusal or low confidence.

**Semantic cache** (`weave/control/semantic_cache.py`, `[gateway.cache]` in `policy.toml`). The two single-shot
agents (Spec Analyst extraction, Broadcast judge) reuse a stored reply for an identical prompt, or a near-identical
one (cosine >= 0.95) that has exactly the same numbers and identifiers. Same agent, model and system prompt only.
A hit costs nothing and is audited with `cache_hit`; agent tool loops are never cached. It needs the local
Postgres (`docker compose up -d`) and models and otherwise switches itself off. Empty it with
`python -m weave cache-clear`.

**Intent qualifier** (`weave/cell/intent.py`, `[intent]` in `policy.toml`). When you leave the cell on "auto", the
cell is scored from its profile (`cells.toml`, its repo), the nearest signed past changes and the Spec Analyst's
guess. The scores, the confidence and an early risk hint appear in the G1 view. Too close to call: you choose the
cell. Without the knowledge stack it falls back to name matching. The risk class is still decided from the code graph.

**Audit and review.** `/audit` shows the hash-chained log and verifies the whole chain on every load; `python -m
weave verify` does the same from the CLI. Per change: the run ledger (handoffs, reviews, checks, gates), the diff,
"Who wrote which file" (each write linked to its agent run), each run's timeline at `/run/<id>` with trace links,
and `/trace/<id>` for the exact system prompt, messages and completion.

## What is simplified for the hackathon (and the production swap)

- OPA/Rego: built as the production policy engine (`WEAVE_POLICY_ENGINE=opa`); the Python rules over `policy.toml`
  stay the default so laptops without Docker work. A parity test keeps them identical.
- Temporal -> persisted state machine in SQLite. Steps resume after a restart.
- NATS JetStream -> SQLite `events` table with in-process listeners. A2A between cells is not built (one cell).
- tree-sitter + language servers -> Python `ast` plus regex declarations for Go/TS/JS/Vue.
- pgvector/Postgres, Neo4j -> SQLite + LlamaIndex local store.
- Not built yet: mutation
  testing, Knowledge Curator / self-learning loop, Jira/Confluence connectors (paste the text instead), and the
  parts that need IT-owned infrastructure: OIDC/SSO, Vault and WORM audit storage (PLAN.md section 10).

## Hardening (from independent security and correctness reviews)

- **Agent-written code runs in Docker** (`sandbox = "docker"` per cell): no network, the worktree mounted
  read-only, read-only root, all capabilities dropped, an unprivileged user, and CPU/memory/process limits.
  Without Docker the check fails closed. `sandbox = "local"` exists for development only.
- **Paths:** Windows aliasing is rejected (case, trailing dots and spaces, `:` streams, 8.3 short names, device
  names, `..`, absolute and UNC paths), as are symlinks and junctions. Deny and restricted files are also
  hidden from search, listings and graph lookups.
- **Audit:** a hash chain, plus an HMAC per event with a key outside the data folder, plus a head anchor, so
  edits, truncation and a full rewrite are all detected (key directory: `WEAVE_KEYS`, default
  `%LOCALAPPDATA%\weave-keys`).
- **Model output** is normalised at the boundary (`weave/cell/schema.py`). Agent-authored text passed to other
  agents is wrapped as untrusted data, and envelope tags and chat-turn markers cannot be forged.
- **Gates** are serialised. A G3 merge conflict aborts cleanly. On a GitHub cell, WEAVE pushes only the
  `weave/<id>` branch over the cell's git URL (SSH or HTTPS; never forced, never main) and opens a PR through the
  GitHub API over HTTPS (token in `WEAVE_HOME\secrets\github_token` or `WEAVE_GITHUB_TOKEN`; no `gh` CLI) after the
  secret scan and reviewers pass; the
  clones' push guard stays on. A watcher reads the PR (merged, closed, changes requested), polling less often as it
  gets older, and keeps its state in the database so a restart loses nothing. A restart does not re-run finished agent tasks.
  A retry keeps the reason it stopped.
- **Console:** single-use login link, host allowlist, CSRF on every POST, a strict CSP with no JavaScript, and
  every value escaped. Design-doc approvals and quarantines are audited.

## Policy engine, agent registry and replay

- **OPA (production setting):** `docker compose up -d opa` starts the OPA server (127.0.0.1:8181, `policy/` mounted
  read-only), `python -m weave opa-sync` pushes `policy.toml` to it and prints its status, and
  `WEAVE_POLICY_ENGINE=opa` makes it decide every tool call. If OPA is down every call is denied (`opa.unavailable`).
  The default is `python`, which decides identically (`tests/test_opa_parity.py` checks it; it skips without OPA).
- **Agent registry:** `/registry` (and `/api/agents`, `python -m weave agents`) show one card per agent: level, tools,
  model tier, write scope per cell and a version that changes with its prompt or the policy version.
- **Replay:** on `/trace/<id>` the Replay button re-sends a stored model call, optionally on another model tier, and
  shows both answers with a line diff. It goes through the gateway (budget, kill switch, audit) and never runs tools.

## Known risks

- A process running as your OS user can still read the audit key and the database. Production should write the
  chain to WORM storage (for example S3 Object Lock) and run WEAVE as its own service account.
- The Docker sandbox shares the host kernel. For hostile code at scale, use gVisor/Kata or a separate VM.
- Single user, localhost only: the approver is the OS user. The console has token login, CSRF, a strict CSP and
  no JavaScript.
- Code goes to the model provider configured above, so check it is approved for your repo.
