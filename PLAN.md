# WEAVE: Developer Plan and Guide

This is the guide for anyone who works on WEAVE. It explains what the system does, how each part works, why it
was built that way, what has been done so far, and what is still missing. Read it top to bottom once; after that,
use it as a reference.

Source of truth for intent: the design doc *"WEAVE: Workload Engineering with AI-Validated Execution"*
(Oct 2026, 44 pages). This file explains how the code implements that doc, and where it does not yet.

---

## 1. What WEAVE is, in one paragraph

An engineer writes a change spec (markdown, docx, pdf, text, or pasted Jira/Confluence text). WEAVE turns it into a
signed **Change Intent Spec (CIS)**, plans the work, lets AI agents write the code and the tests on an isolated git
branch, runs deterministic checks in a sandbox, has two independent AI reviewers check the result, and then stops
for a human to approve the merge. Every model call, tool call, decision and human approval is written to a
tamper-evident audit log. Agents can only act within limits set by a policy file. **Humans own every gate; agents
can only stop at a gate, never pass one.**

---

## 2. Status at a glance (honest)

| Area (design doc) | Status | Notes |
|---|---|---|
| Intake: spec to CIS, sentence anchors, G1 | Built | `weave/cell/intake.py` |
| Orchestrator state machine, gates G1 to G3, review loop | Built | `weave/cell/orchestrator.py` |
| Agents: Spec Analyst, Planner, Development, Test, Code Review, Validator | Built | `weave/cell/agents.py` |
| Broadcast agent: decision log, conflict judge, context refresh | Built | `weave/cell/broadcast.py`, `decisions.py` |
| Policy engine: autonomy L0 to L5, scopes, deny lists, kill switch | Built (Python, not OPA) | `weave/control/policy.py`, `policy.toml` |
| AI gateway: budget, pause/kill, guardrails, tiers, traces | Built (not LiteLLM) | `weave/control/gateway.py` |
| Guardrails | Built (regex rules, not Prompt Guard / Presidio) | `weave/knowledge/checks.py`, `gateway.py` |
| Audit: hash chain + HMAC + head anchor | Built (SQLite, not WORM storage) | `weave/control/audit.py` |
| Event bus / CDC of every action | Built (SQLite table, not NATS) | `weave/control/bus.py` |
| Code knowledge graph, versioned, with change events | Built (Python `ast`, not tree-sitter) | `weave/knowledge/codegraph.py` |
| Design-doc RAG (hybrid BM25 + vectors + rerank) | Built (the former AIfluence project) | `weave/knowledge/index.py` |
| Sandboxed checks and tests | Built (Docker) | `weave/cell/workspace.py`, `sandbox/Dockerfile` |
| Admin console with live agents, audit timeline, gates | Built | `weave/console.py`, `live_pages.py` |
| Read-only MCP server for developers | Built | `weave/mcp_server.py` |
| Router (cell + model) | **Partial**: simple name match; fixed tier per role | `cells.route()`, `config.MODEL_TIERS` |
| Intent qualifier (kNN + classifier + confidence) | **Not built** | workload comes from the Spec Analyst's output |
| Semantic cache | **Not built** | no cache code exists |
| Security Audit agent | **Built** | L1 read-only LLM agent, in parallel with Code Review and the Validator; critical/high findings block and go back to the builders. Runs alongside the secret scan and dependency-file block |
| Observability agent, Knowledge Curator | **Not built** | |
| Mutation testing, self-learning loop, adapters | **Not built** | |
| Multi-cell federation (A2A), Jira/Confluence connectors, SSO | **Not built** | one cell, paste text, OS user is the approver |

"Built" means it exists, is tested offline, and has been exercised in live runs on a real model.

---

## 3. Quick start

```powershell
uv sync                                        # Python 3.12 environment from uv.lock
docker build -t weave-sandbox:py312 sandbox/   # once: container that runs agent-written code
uv run python -m weave demo-init               # demo repo C:\weave-data\repos\k8s-restore + code graph
uv run python -m weave web                     # prints a single-use login URL; open it once
uv run python -m pytest tests -q               # 74 offline tests, no model calls
```

In the console: upload `demo/specs/pvc-single-restore.md`, then follow the gates. Watch agents at `/live`.
`demo/specs/injected-spec.md` contains a prompt-injection attempt, to show the guardrails.

Model access: if `ANTHROPIC_API_KEY` is set, WEAVE uses the Anthropic SDK. Otherwise it runs `claude -p`
(Claude Code CLI) headless with all tools disabled, using your Claude Code login. A full run of the PVC spec costs
about $1.20 to $1.30 and takes about 3 minutes plus your gate decisions.

---

## 4. The big picture

### 4.1 Layers

```mermaid
flowchart TB
  H[Engineer] -->|spec| I[Intake: Spec Analyst]
  I -->|draft CIS| G1{{G1: human signs CIS}}
  G1 --> P[Planner: task DAG + contracts]
  P --> G2{{G2: human approves plan}}
  G2 --> B[Development + Test, in parallel]
  B --> C[Deterministic checks in Docker]
  C -->|fail| B
  C --> R[Code Review + Validator, in parallel]
  R -->|blocking finding, max 3 rounds| B
  R --> G3{{G3: human approves PR}}
  G3 --> M[Cell with a url: GitHub PR review, merged there. Otherwise merge. Then code graph rebuild]
  subgraph Control plane
    POL[Policy engine]
    GW[AI gateway]
    AUD[Audit chain]
    BUS[Event bus / CDC]
  end
  B -.every tool call.-> POL
  B -.every model call.-> GW
  POL -.-> AUD
  GW -.-> AUD
  AUD -.-> BUS
  BUS -.kg.node.changed, decisions.-> BC[Broadcast agent] -.context refresh.-> B
```

- **Control plane** (`weave/control/`): decides what is allowed and records what happened. It never writes code.
- **Cell** (`weave/cell/`): one team of agents for one workload on one platform (v1 has one cell: Kubernetes on
  Linux, `cells.toml`). It turns a signed CIS into a reviewed branch.
- **Knowledge** (`weave/knowledge/`): code graph plus design-doc search, shared by agents and developers.
- **Console** (`weave/web.py`, `console.py`, `live_pages.py`, `kb_pages.py`): the human side. Gates, live view, audit.

### 4.2 One change, as a story

1. The engineer uploads a spec. `orchestrator.submit()` stores it and starts a background thread for the change.
2. **Intake.** The Spec Analyst (a model with no tools) maps the spec to a CIS. Every requirement must cite the
   sentence it came from. Deterministic code then looks up the named classes and functions in the code graph,
   computes the blast radius, and sets the risk class, autonomy ceiling and budget from `policy.toml`.
3. **G1.** The change stops. The engineer reads the CIS, answers questions (which redrafts it) or signs it. Signing
   freezes the CIS and stores its SHA-256. The engineer may lower the autonomy ceiling, never raise it.
4. **Planning.** The Planner reads the code and writes a task DAG plus interface contracts.
5. **G2.** The change stops. The engineer approves the plan or sends it back with feedback.
6. **Build.** WEAVE creates a git worktree on branch `weave/<change-id>`. The plan's contracts are committed to the
   decision log. Development and Test run at the same time, each with its own write scope.
7. **Checks.** A clean snapshot of the branch runs in Docker: tests, then a secret scan, a write-scope check, a
   dependency-file check and an empty-change check. Failure sends the output back to Development.
8. **Review.** Code Review and the Requirements Validator run in parallel. A blocker or major finding, or a must-have
   requirement not met, sends the change back to Development. After 3 rounds it escalates to a human.
9. **G3.** For a cell with a `url`, G3 is the GitHub pull request review: when the checks and reviewers pass, WEAVE
   pushes the branch and opens the PR itself, and the approval and merge happen on GitHub (no console click). For a
   cell without one, the change stops: the engineer sees the diff, check results, traceability matrix and review
   findings, then approves (merged locally with signed trailers) or requests changes.
10. After a merge (local, or seen by the PR watcher), the code graph rebuilds and publishes `kg.node.changed` for
    whatever moved.

---

## 5. Repository layout

```
AIfluence/                      project folder (kept its old name; the package is `weave`)
  PLAN.md                       this file
  README.md                     short user guide
  policy.toml                   policy rules (autonomy, tool allow-lists, risk profiles, deny/restricted paths)
  cells.toml                    cell registry (repo, write scopes, checks, sandbox)
  sandbox/Dockerfile            image that runs agent-written code
  demo/k8s-restore/             demo repo template (copied by demo-init)
  demo/specs/                   sample specs
  tests/                        offline test suites
  weave/
    __main__.py                 CLI: web, demo-init, mcp, verify, graph, prune, fetch-models, reindex, search
    config.py                   paths, model tiers, prices, limits
    db.py                       SQLite schema and helpers (control plane)
    demo.py                     demo-init implementation
    maintenance.py              retention (prune)
    narrate.py                  turns audit events into plain-English sentences
    web.py                      FastAPI app, security middleware, CSS, page shell
    console.py                  dashboard, change page, gates, audit, traces, policy, graph pages
    live_pages.py               live agents, run timeline, CDC JSON feed
    kb_pages.py                 design-doc pages (upload, history, diff, quarantine)
    mcp_server.py               read-only MCP server for developers
    control/
      policy.py                 policy engine (allow/deny every tool call, path validation)
      gateway.py                AI gateway (every model call) and model backends
      audit.py                  tamper-evident audit chain
      bus.py                    event bus / CDC stream
    cell/
      cells.py                  reads cells.toml, routes a spec to a cell
      intake.py                 Spec Analyst: spec to CIS, grounding, risk
      schema.py                 coerces model output into strict shapes
      orchestrator.py           state machine, gates, admin controls, graph watcher
      agents.py                 agent runtime, tools, role prompts
      decisions.py              shared decision log
      broadcast.py              Broadcast agent (subscriptions, inbox, conflict judge)
      workspace.py              git worktrees, file tools, snapshots, sandbox runner
    knowledge/
      codegraph.py              code knowledge graph + overlay + change events
      index.py                  design-doc hybrid search (LlamaIndex)
      store.py, service.py      design-doc commit history (git-style, hash-chained)
      parse.py, _pdfworker.py   safe docx/md/pdf parsing
      docmodel.py, checks.py    sections/diffs; injection and secret patterns
```

About 4,900 lines of Python in `weave/`.

Data lives **outside OneDrive** so specs, code and traces are never synced by accident:

| Path | Holds |
|---|---|
| `C:\weave-data\weave.db` | control-plane database (`WEAVE_HOME` overrides the folder) |
| `C:\weave-data\worktrees\<change>` | one git worktree per change |
| `C:\weave-data\repos\k8s-restore` | demo repo |
| `C:\weave-data\knowledge\` | design-doc store, vector index, local models |
| `%LOCALAPPDATA%\weave-keys\` | audit HMAC key and head anchor (`WEAVE_KEYS` overrides) |

---

## 6. Change lifecycle (state machine)

Statuses are stored in `changes.status`. Running states are driven by a background thread (`_drive`), and human
states wait for a POST from the console.

| Status | Who acts | What happens next |
|---|---|---|
| `intake` | Spec Analyst | `await_g1` |
| `await_g1` | **Human** | sign: `planning` (or `building` in the low-risk fast lane); answer questions: `intake` |
| `planning` | Planner | `await_g2` |
| `await_g2` | **Human** | approve: `building`; send back: `planning` |
| `building` | Development + Test | `checking` |
| `checking` | System | pass: `reviewing`; fail: `building` (next round) or `escalated` |
| `reviewing` | Code Review + Validator | clean: `await_g3`; blocking: `building` (next round) or `escalated` |
| `await_g3` | **Human** (cells without a `url`) | approve: `merged` (or `approved` if the checkout is dirty); request changes: `building` |
| `pr_open` | **Human, on GitHub** (cells with a `url`) | the watcher sets `merged`, or `rejected` if the PR is closed unmerged; changes requested: `building` (new round), then back to `pr_open` |
| `escalated` | **Human** | retry, request changes (only if something was built), or reject |
| `merged`, `approved`, `rejected`, `failed`, `killed` | none | final |

Key rules and why:
- **Rounds.** At most `MAX_REVIEW_ROUNDS = 3` automatic build rounds, then escalate, so cost and loops are bounded.
  A human retry grants 3 more (`plan.round_limit`) and passes the escalation reason as feedback.
- **Fast lane.** For risk `low`, the plan is drafted during intake, so G1 and G2 become one approval.
- **Restart safety.** On start, `resume_all()` picks up running changes. Agent tasks that already wrote a handoff
  for the current round are skipped, so a crash never pays for the same work twice.
- **Kill.** The kill flag is checked before every model call, before every tool call and between steps.
- **Gates are serialized** (`_serial` lock), so a double click cannot pass a gate twice.
- **Merge conflicts** abort cleanly (`git merge --abort`) and leave the change at G3.
- **GitHub failures** (push or `gh` fails, `gh` missing) are audited as `change.pr_failed` and escalate the change,
  so the human can approve the escalation and try again. Opening twice reuses the open PR.

---

## 7. Components in detail

### 7.1 Intake and the Change Intent Spec (`cell/intake.py`)

- **Normalize.** The spec is parsed (docx/md/pdf/txt) to markdown, and every sentence gets an id `[S1]`, `[S2]`, ...
- **Extract (quarantined).** The Spec Analyst model has **no tools** and sees the spec wrapped as untrusted data. It
  returns requirements, Given/When/Then acceptance criteria, constraints, out of scope, entities, questions and
  warnings. Why no tools: the spec is the most likely place for a prompt injection, so the model that reads it must
  be unable to act (the "CaMeL" pattern in the design doc).
- **Coerce.** `schema.cis()` forces the output into a strict shape (ids, strings, lists), so nothing downstream can
  crash on an odd model reply. Fields citing no real sentence are marked `untraced`.
- **Ground.** Each entity name is looked up in the code graph (`codegraph.find`). Unresolved identifiers become
  questions for the author.
- **Blast radius and risk.** `codegraph.impact()` returns the files, their callers and their tests.
  `classify_risk()` is deterministic: security-sensitive path gives critical, public API in the radius gives high,
  more than 2 files or a feature gives medium, otherwise low.
- **Risk profile** (`policy.toml [risk.*]`):

| Risk | Autonomy ceiling | Budget | Plan model | Fast lane |
|---|---|---|---|---|
| low | L3 | $1.50 | default | yes |
| medium | L3 | $4.00 | default | no |
| high | L2 | $8.00 | default | no |
| critical | L2 | $20.00 | high (Opus) | no |

- **Design-doc context.** The top 3 matching passages from the design-doc search are attached to the CIS.

### 7.2 Policy engine (`control/policy.py`, `policy.toml`)

Every tool call goes through `policy.check(agent, tool, args, change, cell)`. It returns allow or deny **and the
rule id that decided it**, so the audit log can answer "why was this blocked?".

Order of checks:
1. Kill switch (global or this change): `kill.switch`.
2. Tool on the agent's allow-list: `tool.allowlist`.
3. Effective autonomy = min(agent `max_level`, CIS ceiling, cell `max_level`) must be at least the tool's level:
   `autonomy.ceiling`.
4. If there is a `path`: it must be a clean relative path (`scope.escape`), not on the deny list (`scope.deny`), not
   security-restricted (`data.restricted`), and for writes inside the agent's write scope (`scope.write`) and not a
   dependency file (`supply_chain.dependency`).

Autonomy levels (design doc): L0 observe, L1 suggest, L2 draft, L3 act in a sandbox, L4/L5 off in v1. Tool levels:
reads L0, `propose_decision` L1, writes L2, `run_tests` L3. Example: on a high-risk change the ceiling is L2, so the
Test agent may write tests but `run_tests` is denied, and the orchestrator's own checks run them instead.

Path hardening (`clean_path`), added after the security review. It rejects absolute, drive and UNC paths, `..`,
`:` (NTFS alternate data streams), segments ending in `.` or a space (Windows strips them, so `src/.env.` would
write `.env`), control characters, Windows device names (`con`, `nul`, ...) and 8.3 short names (`SECRE~1`). On
Windows, matching is case-insensitive (`.GIT` is `.git`). An empty path means the repo root (for listing only).

The deny list includes `.git`, `.gitignore`, `.gitattributes`, `.gitmodules`, `.env`, keys and certificates.
Restricted paths (`**/secrets/**`, `**/crypto/**`) are never sent to an external model. Deny and restricted files
are also hidden from `list_files`, `search_code` and graph lookups (`policy.hidden`).

### 7.3 AI gateway (`control/gateway.py`)

The only path to a model. `gateway.call()` runs these steps:
1. Wait while the change is paused; stop if killed.
2. Budget check: raise `BudgetExceeded` when `spent >= budget`. Budgets are checked before each call, so two
   parallel agents can overshoot by one call each.
3. **Input guardrails:** redact secrets and PII (`control/guards.py`) in the system prompt and every message; count
   injection patterns in the newest message (flagged, not blocked, because the content is already wrapped as data).
   PII becomes `[REDACTED PII:<type>]` for email, phone, payment card (Luhn), US SSN, Aadhaar (Verhoeff), PAN and
   IBAN (mod 97); placeholder domains (example.com, `.test`, localhost) and noreply addresses are left alone, and
   per-type counts go in the verdicts as `input_pii_redacted`. `call_tools` does the same for every content block.
4. Pick the model from the tier: small `claude-haiku-5-5`, default `claude-sonnet-5-5`, high `claude-opus-5-5`.
   `call_json` chooses the tier through the router (below); `call` and `call_tools` use the tier they are given.
5. Call the backend.
6. **Output guardrails:** redact secrets from the reply.
7. Store a trace row (full prompt and completion), update the change's spend and the agent run's tokens, and write
   a `model.call` audit event (prompt SHA-256, tokens, cost, guardrail verdicts, run id).

`call_json()` adds a schema guardrail: parse the reply as JSON (the **last** valid object, because models sometimes
send a draft and then a correction), check required keys, and if that fails retry up to 3 times with the error fed
back. Then two output guards run on the parsed object (`guards.check_output`):
- **Grounding:** every finding or citation with a `file` (and optional `line`) must exist in the change's worktree
  (the cell repo before there is one), with the line inside the file. Failures are kept and marked
  `"ungrounded": true`, never dropped, so an ungrounded blocker still blocks. Verdict `output_grounding` and audit
  event `guardrail.output` carry the counts.
- **Scope:** a Development or Test report that lists files outside its write scope in `cells.toml`, or on the policy
  deny or restricted lists, gets verdict `output_scope_violations` and an audit event. The policy engine already
  blocks those writes; this catches a report that claims them.

**Router** (`control/router.py`, `[router]` in `policy.toml`). `call_json` starts on the cheapest tier the policy
allows for the agent (`[router.start]`: Spec Analyst and Broadcast `small`, everything else `default`) and climbs the
ladder small, default, high. The start tier is the higher of the policy tier and the caller's `tier`, so the caller's
tier is a floor: critical-risk planning asks for `high` and stays on `high`. A caller that passes no tier (the Spec
Analyst) takes the policy tier alone. It moves up one tier when a tier fails `escalate_after` (2) schema attempts,
when the backend refuses ("declined"), or when the reply's top-level `confidence` is below `min_confidence` (0.5).
The top tier fails as before. It does not move up when the change has less than `min_budget_to_escalate_usd` left.
Each move is a `router.escalate` audit event (agent, from, to, reason); the trace and `model.call` audit rows show
the tier actually used.

Backends (`config.BACKEND`, override with `WEAVE_BACKEND`):
- `claude-cli`: `claude -p --tools "" --setting-sources "" --strict-mcp-config --no-session-persistence` in an empty
  temp folder. Tools are off, so the model can only return text, and your CLAUDE.md is not loaded (checked). Turns
  are marked with a random per-call tag so file content cannot fake an `[ASSISTANT]` turn.
- `anthropic`: the Anthropic SDK, effort `medium`, server-side refusal fallback for Sonnet/Opus.

### 7.4 Guardrails summary

| Where | Guardrail | Code |
|---|---|---|
| Spec input | quarantined extractor (no tools), sentence tracing, injection warning | `intake.py` |
| Every model call | secret redaction in and out; PII redaction in; injection patterns flagged | `gateway.redact`, `guards.redact_pii`, `checks.SECRETS/INJECTION` |
| Every model reply | JSON schema check with feedback retry; strict shape coercion | `call_json`, `schema.py` |
| Every JSON reply | findings and citations grounded in real files and lines; writer reports inside write scope | `guards.check_output` |
| JSON model calls | cheapest tier first, escalation on failure, refusal or low confidence | `router.py`, `[router]` |
| Tool results and agent text | wrapped as untrusted data; envelope tags cannot be forged (`<` becomes `&lt;`) | `agents.neutralize/wrap` |
| Every tool call | policy engine | `policy.check` |
| Code execution | Docker sandbox on a clean snapshot | `workspace.run_in_cell` |
| Diff | secret scan of added lines; `--text` so nothing hides as binary | `step_checking`, `workspace.diff` |

Secret patterns cover private key blocks, `sk-ant-` and other `sk-` keys, AWS, GitHub and Slack tokens, JWTs,
Bearer tokens, URL credentials (`postgres://user:pass@`) and key=value in common syntaxes (`KEY=`, `"key": "..."`,
camelCase such as `dbPassword`, `AccountKey=`).

### 7.5 Agent runtime (`cell/agents.py`)

One loop for every role (`run_agent`). The protocol is the same for both model backends: the model replies with one
JSON object

```json
{"thought": "short reasoning", "actions": [{"tool": "read_file", "args": {"path": "src/a.py"}}]}
```

and ends with `{"tool": "finish", "args": {...report...}}`. Up to 6 actions per turn and 30 turns per task.

For each action, `dispatch()` does this:
1. Policy check, plus a **write lease** (one task may write a given file at a time).
2. An audit event (`tool.call` or `policy.deny`) **before** the action runs, carrying the run id and the decision-log
   version the agent acted on.
3. Subscribe the run to that file (for Broadcast).
4. Execute, then wrap the output as untrusted data.
5. After a successful write, rebuild the change's overlay graph (which emits change events).

Before each model call, pending Broadcast notices are added as a CONTEXT REFRESH, and the next reply is logged as
the acknowledgement. Context is bounded: only the last 3 turns keep full content.

Every run is a row in `runs` (agent, task, model, autonomy level, status, steps, tokens, cost, last action,
subscriptions, final report). That is what `/live` shows.

Tools: `list_files`, `read_file`, `search_code`, `find_symbol`, `callers_of`, `search_designs`, `read_decisions`,
`propose_decision`, `write_file`, `replace_in_file`, `run_tests`, `finish`. Which agent may use which is in
`policy.toml`.

### 7.6 The agents

| Agent | Kind | Model | Max level | Writes | Output |
|---|---|---|---|---|---|
| Spec Analyst | quarantined model + deterministic grounding | Sonnet | L1 | nothing (no tools) | CIS draft |
| Planner | model agent, read-only tools | Sonnet (Opus if critical) | L2 | nothing | task DAG + contracts |
| Development | model agent | Sonnet | L2 | `src/**` | code + handoff |
| Test | model agent | Sonnet | L3 | `tests/**` | tests + handoff |
| Code Review | model agent, comment only | Sonnet | L1 | nothing | findings with severity |
| Requirements Validator | deterministic matrix + model check | Sonnet | L1 | nothing | verdict per requirement |
| Broadcast | rules + small-model judge | Haiku | L1 | nothing | commits, rejections, notices |

Handoff records (what Development and Test write when they finish) carry the summary, how each requirement was
addressed, decisions, rejected alternatives, assumptions, known gaps and files. Reviewers read handoffs, never the
agent's scratch work.

**Code Review** works in two passes: line review (errors, None handling, leaks, concurrency, API misuse), then a
design review against the CIS, decisions and handoffs. Blocker or major findings send the change back.

**Requirements Validator**:
- Deterministic part (`orchestrator.traceability`): for each requirement, the changed code files (from plan tasks
  and handoffs) and the test lines that name the requirement id.
- Model part: a verdict per requirement (met, partial, not_met, unverifiable) with evidence, plus scope creep and
  constraint violations.
- Blocking: any must-have that is not `met`, any must-have with no test naming it, any constraint violation.
  Verdicts are never cached.

### 7.7 Decision log and Broadcast agent (`cell/decisions.py`, `cell/broadcast.py`)

Agents never call each other. They share decisions through a per-change log:
1. **Propose:** an agent calls `propose_decision(type, scope, text)`. The Planner's contracts are proposed
   automatically before the build.
2. **Check (rules first):** same type and overlapping scope with identical text means already committed; same
   author means it supersedes the old one; a different author goes to the **Haiku judge**, which decides whether
   the two really contradict. The judge fails closed: any error counts as a conflict.
3. **Commit or reject:** a conflict is rejected, and the agent is told to follow the committed decision. A human
   resolves disagreements; agents never vote.
4. **Broadcast:** `decision.committed` and `kg.node.changed` events go to the Broadcast listener. Every running run
   whose subscriptions overlap gets an inbox notice, which is delivered before its next model call and acked after.

Subscriptions start with the run's task files. The Test agent also subscribes to the Development files, so when
Development edits `pvc.py`, the Test agent is told what changed.

### 7.8 Code knowledge graph and change events (`knowledge/codegraph.py`)

- **Nodes:** file, module, class, function, method, test (Python via `ast`); declarations only for Go/TS/JS/Vue.
  Each node has the commit SHA it came from and a content signature (hash of its source).
- **Edges:** `defines`, `imports`, `calls` (by name), `tested_by`, `module_of`.
- **Three graphs:**
  - main graph per cell (cell id, from the base branch);
  - overlay per change (`cell@change`, from the worktree on disk, uncommitted edits included); agents query the
    overlay first;
  - rebuilt by the watcher every 15 s if main moved, and after every merge.
- **Change events (CDC):** every rebuild diffs node signatures and publishes `kg.node.changed` with the added,
  modified and removed node ids and the affected files, including files that call changed or removed nodes (1-hop
  ripple, computed from the old edges).
- **Locks:** one writer per graph, because Development and Test write in parallel.
- **Performance:** source segments are sliced from lines split once (linear); file contents come from one
  `git cat-file --batch` call.

### 7.9 Event bus / CDC (`control/bus.py`)

`audit.record()` publishes every event to the `events` table too. So the bus is a change-data-capture stream of
everything: agent spawn/finish, tool calls, denials, model calls, decisions, graph changes, broadcasts, gates and
status changes. In-process listeners (Broadcast) are called synchronously. External consumers read
`/api/events?after=<seq>&topic=<prefix>&change=<id>` by cursor. Unlike the audit chain, the bus may be pruned.

### 7.10 Audit (`control/audit.py`)

- Every event stores the hash of the previous event (a hash chain), so editing any event breaks the chain.
- Every event also stores an **HMAC** of its hash, keyed by a secret in `%LOCALAPPDATA%\weave-keys` (outside the data
  folder), so a full rewrite with recomputed hashes fails without the key.
- A **head anchor** file (newest seq and hash, also outside the data folder), so deleting the newest events is
  detected.
- `verify()` returns intact or not, the number checked, and the reason. The console checks it on every dashboard and
  audit page load; `python -m weave verify` does it from the CLI.
- Older events written before the HMAC existed still verify by hash only.
- Limit: a process running as the same OS user can read the key. Production needs WORM storage.

### 7.11 Workspace, snapshot and sandbox (`cell/workspace.py`)

- **Worktree:** `git worktree add -b weave/<id>`, never your own checkout. Agent commits use the author
  `WEAVE Agent` and trailers `WEAVE-Change`, `WEAVE-CIS`, `Sponsored-by`. The G3 merge commit adds `Approved-by`.
- **GitHub PR as G3** (`cell/github.py`, cells with a `url`): the clone's `origin` push URL stays
  `no-push://weave-never-pushes`. When a round passes the checks (the secret scan included, because the branch now
  leaves the machine without a human click) and the three reviewers, the judge pushes `weave/<id>` to the cell's URL by
  naming it in the command, never forced and never the base branch, and runs `gh pr create` (or reuses the open PR).
  The body holds the change id, CIS sha256, "opened by WEAVE after automated checks and reviews; approval happens in
  this PR review" (an approved escalation names the human and what it overrode), a requirement summary, the last
  round's checks and reviews, and the round count. `owner/repo` is parsed strictly from
  `https://github.com/<owner>/<repo>(.git)`.
- **Long-open PRs** (`watch_prs`): a PR may stay open for weeks, so the watcher keeps all its state in the `changes`
  row (`pr_checked_at`, `pr_activity_at`, `pr_last_review_at`, `pr_decision`, `pr_reviewer`, `pr_flags`) and a restart
  loses nothing. It asks `gh pr view` every 60 s for the first day after the PR opened or last had activity, every
  10 minutes up to 7 days, then hourly, so a backlog stays far under the GitHub rate limit. Merged: the base branch is
  fetched into the clone (fast-forward only when that is safe), the code graph and vector index are rebuilt, the G3
  gate is recorded with the GitHub login(s) of the approving reviews (else the merger) as approver, and the change is
  `merged`. Closed unmerged: `rejected`, with a rejected G3 record. A review that requests changes (newer than
  `pr_last_review_at`) becomes untrusted human feedback (review body plus inline comments), gets a fresh budget like a
  retry, and runs a new round; the new commits are pushed to the same branch (never forced) and the same PR updates.
  At the round limit it escalates in the console. A conflicting PR gets a note (`change.pr_conflict`, once; WEAVE never
  rebases it) and a PR with no activity for `PR_STALE_DAYS` (7) a note (`change.pr_stale`, once).
- **File tools** go through `_resolve`, which rejects symlinks and junctions on the path and anything resolving
  outside the worktree.
- **Snapshot:** checks and tests never run on the live worktree. `snapshot()` copies exactly what git would commit
  (tracked plus untracked, never ignored), minus deny and restricted files. Why: an agent could otherwise hide a
  `conftest.py` with `.gitignore` to fake passing tests, or make code print `.env` into the test output.
- **Sandbox:** `run_in_cell()` is the only way repo code runs. With `sandbox = "docker"` (the default when unset):
  no network, a read-only root, the snapshot mounted read-only at `/work`, a small `/tmp`, all capabilities dropped,
  no privilege escalation, an unprivileged user (uid 10001), 256 processes, 1 GB memory, 2 CPUs, and a kill on
  timeout. If Docker is not available the check fails; it never falls back to your machine. `sandbox = "local"` is
  for development only.
- **Git calls** use `core.quotepath=off` (non-ASCII paths come back verbatim), `core.fsmonitor=false`, `-z` output
  where paths are parsed, and `diff --text --no-ext-diff --no-textconv`.

### 7.12 Deterministic checks (`orchestrator.step_checking`)

They run before any model review, so failures cost no review tokens:
1. The cell's check commands (`cells.toml checks`, pytest for the demo), in the sandbox.
2. A secret scan of every added diff line.
3. Write scope: every changed file must be in the Development or Test scope.
4. Dependency files (`requirements*.txt`, `pyproject.toml`, `go.mod`, `package.json`, `setup.py`) must not change.
5. The round must change at least one file.

Any failure goes back to Development with the output, as the next round.

### 7.13 Console (`web.py`, `console.py`, `live_pages.py`)

Security: bound to 127.0.0.1; host allowlist (DNS rebinding); a **single-use** login link that sets an
HttpOnly, SameSite=Strict, 8-hour cookie; a CSRF token on every POST plus Sec-Fetch-Site/Origin checks; a strict
CSP with **no JavaScript at all**; every value HTML-escaped. Live pages refresh with `<meta refresh>`.

| Page | Purpose |
|---|---|
| `/` | stats, **Waiting for you** (every change at a human gate and what it needs), **Open PRs** (waiting on GitHub), submit spec, control plane, all changes |
| `/change/<id>` | step bar (human gates marked), **GitHub review** panel for a PR (link, review decision, last reviewer, days open, conflict and stale flags, last checked), **YOUR DECISION** panel, CIS, plan, evidence, agents, who wrote which file, diff, decision log, **Human decisions**, plain-English activity, raw ledger, model calls, original spec |
| `/live` | running agents (model, level, step, tokens, cost, current action), roster, protocols, event stream |
| `/run/<id>` | one agent run: timeline, subscriptions, broadcast notices, final report |
| `/audit` | plain-English audit timeline with tamper check; filters: human, agent, blocked, model, knowledge, system |
| `/trace/<id>` | exact system prompt, messages and completion of one model call |
| `/policy` | effective autonomy per cell, agent and risk; raw `policy.toml` and `cells.toml` |
| `/graph` | code graph search and rebuild |
| `/kb` | design docs: upload, history, diff, approve, quarantine, revert |
| `/api/events` | CDC stream as JSON |

`narrate.py` turns each event into a sentence, for example "Policy blocked the Test agent from running the tests:
its autonomy level is too low for this. (run_tests needs L3; test runs at L2 for this change)". Consecutive reads by
one agent collapse into one line.

### 7.14 Design-doc knowledge (`knowledge/index.py` and friends)

This is the former AIfluence project. Uploaded design docs get a git-style, hash-chained history (revert, quarantine,
approve/reject flagged uploads). Search is LlamaIndex: sentence chunks of 256 tokens, vector search
(`bge-small-en-v1.5`) plus BM25, fused, then a cross-encoder rerank (`ms-marco-MiniLM-L-12`). Results below a score
of -6 are refused. Everything runs offline after `python -m weave fetch-models`. Measured on 5 sample docs: hit@1
94%, hit@3 100%; not yet measured on real docs. Agents use it through `search_designs`; developers through MCP.

### 7.15 MCP server (`mcp_server.py`)

`python -m weave mcp` (stdio, read-only), registered in Claude Code as `weave`. Tools: `search_designs`,
`list_designs`, `get_design`, `find_code` (configured cells only, hidden files filtered). Nothing in MCP can write.

---

## 8. Data model (`weave/db.py`)

| Table | Holds |
|---|---|
| `changes` | one row per change: status, cell, CIS and its hash, plan, risk, ceiling, budget, spend, round, branch, worktree, flags |
| `audit` | hash-chained, HMAC'd events (never pruned) |
| `events` | CDC stream (pruned by retention) |
| `traces` | full prompt/completion per model call, linked to the run |
| `runs` | one row per agent run (live view) |
| `ledger` | run ledger: CIS versions, plans, handoffs, checks, reviews, validations, gate records, human feedback |
| `decisions` | shared decision log |
| `inbox` | Broadcast notices per run (delivered / acked) |
| `nodes`, `edges` | code graphs (main and overlays) |
| `settings` | kill switch, graph SHA per cell |

Migrations: `db.MIGRATIONS` adds columns with `ALTER TABLE` and ignores "already exists".

---

## 9. Configuration reference

### `cells.toml` (one block per cell)

| Key | Meaning |
|---|---|
| `workload`, `platform` | used for routing a spec to this cell |
| `repo` | path, relative path, or `@data/...` inside `WEAVE_HOME` |
| `url` | optional `https://github.com/<owner>/<repo>.git`: G3 is the review of a PR opened there, instead of a console G3 and local merge |
| `base_branch` | branch worktrees start from and merges go into |
| `max_level` | highest autonomy any agent may have in this cell |
| `public_api` | paths that raise the risk to high when in the blast radius |
| `security_sensitive` | paths that make the risk critical |
| `checks` | deterministic check commands (`{python}` = interpreter) |
| `test_command` | what `run_tests` runs |
| `env` | the only environment variables checks get |
| `sandbox`, `sandbox_image` | `docker` (default) or `local`; image name |
| `[scope]` | write scope per agent (globs) |

### `policy.toml`

`[autonomy]` tool levels, `[agents.<name>]` max level and tool list, `[risk.<class>]` ceiling, budget, plan tier and
fast lane, `[router]` tier ladder, per-agent start tier and escalation limits, `[paths]` deny, restricted and
dependency files. Change it by reviewed PR only; it is reloaded when the
file changes.

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `WEAVE_HOME` | `C:\weave-data` | data folder |
| `WEAVE_KEYS` | `%LOCALAPPDATA%\weave-keys` | audit key and anchor |
| `WEAVE_POLICY`, `WEAVE_CELLS` | project files | alternate config |
| `WEAVE_BACKEND` | `anthropic` if a key is set, else `claude-cli` | model backend |
| `ANTHROPIC_API_KEY` | none | SDK credentials |
| `WEAVE_MIN_SCORE` | -6 | design-doc search refusal threshold |
| `WEAVE_ALLOW_DOWNLOAD` | unset | only `fetch-models` sets it |

Limits in `config.py`: model timeout 600 s, 3 review rounds, 30 agent steps, check timeout 300 s, tool output cut to
12,000 characters.

### CLI

`web`, `demo-init [--force]`, `mcp`, `verify`, `graph <cell>`, `prune --days N`, `fetch-models`, `reindex`,
`search "<query>"`.

---

## 10. Security model

| Threat | Defence |
|---|---|
| Prompt injection in specs, code or docs | quarantined extractor, untrusted-data envelopes, unforgeable tags and turn markers, injection flags, policy on every tool call |
| Agent writes outside its scope or reads secrets | allow-lists, autonomy levels, write scopes, deny/restricted lists, Windows path-alias blocking, symlink rejection, hidden files in search/list/graph |
| Agent-written code attacks the host | Docker sandbox on a clean snapshot, no network, read-only, no capabilities, fail closed |
| Fooling the checks or the reviewers | snapshot excludes ignored files; `.gitignore`/`.gitattributes` denied; `--text` diffs; secret scan |
| Secrets sent to the model | redaction in and out of every call; restricted files never readable |
| Tampering with the record | hash chain + HMAC + head anchor; verified on every page load |
| Local web attacks | host allowlist, single-use login, strict cookie, CSRF, CSP without scripts, escaping |
| Runaway cost or loops | per-change budget, step and round limits, pause and kill switches |
| Separation of duties | agents cannot approve; only console POSTs pass gates; merges carry `Approved-by` |

Known limits: same-OS-user processes can read the audit key and database; Docker shares the host kernel; there is a
single user; and the configured model provider receives the code.

---

## 11. Testing

All tests run offline: `uv run python -m pytest tests -q` (74 tests, about 30 s). A scripted fake model replaces the
backend through `gateway.BACKENDS[config.BACKEND]`, so no money is spent and results are deterministic.
`tests/conftest.py` points `WEAVE_HOME` and `WEAVE_KEYS` at temp folders and builds the demo repo once.

| File | What it covers |
|---|---|
| `test_e2e.py` | a full change through G1, G2 and G3 with a review loop, a policy denial, a merge, runs, CDC, overlay events, broadcast delivery and the Haiku judge; kill switch |
| `test_control.py` | policy rules, ceiling, kill switch, audit tamper detection, guardrails, code graph, JSON parsing |
| `test_adversarial.py` | console auth, CSRF, XSS, odd model shapes; about 30 path-bypass variants; symlinks; git option injection; garbage model output; secrets; budget; pause; kill; double gates; ceiling; concurrent changes; idempotent worktrees |
| `test_regressions.py` | one test per finding from the independent reviews (audit truncation and rewrite, leaks, redaction, envelopes, option injection, G2 bypass, merge conflict, restart, ripple, parse speed, sandbox escape, snapshot, git metadata, non-ASCII paths, report shapes) |

How to add a test: start from `test_e2e.FakeModel` (it switches on the role line in the system prompt) or call the
unit under test directly. For console tests use the shared `client` fixture: the login link is single-use, so one
login is shared by every test.

Live verification (costs real tokens): run the console, upload a demo spec, approve gates, and inspect `/live`,
`/audit` and the change page. Past runs cost $0.49 to $1.28.

Known flake: one intermittent failure was seen once in six full runs and did not reproduce in the next five. It is
probably a timing-based test (pause, kill or concurrency). Still to investigate.

---

## 12. Key decisions and why

| Decision | Why | Rejected alternative |
|---|---|---|
| Reuse AIfluence as the knowledge layer | it was already a safe, audited, offline hybrid RAG | a new RAG from scratch |
| SQLite + threads instead of Postgres, Temporal, NATS, OPA | one-person hackathon: one file, zero ops; same shapes and rule ids, so they can be swapped later | running about 15 services locally |
| JSON-action protocol instead of native tool use | identical across `claude -p` and the SDK; WEAVE owns every tool call, so policy and audit see everything | each backend's own tool loop (`claude -p` tools would bypass the policy engine) |
| `claude -p` backend | works with a Claude Code login, no API key approval needed for the demo | SDK only |
| Model tiers from the design doc (Haiku/Sonnet/Opus) | the doc's pilot plan | self-hosted SLM (Phase 3 in the doc) |
| Deterministic risk from the code graph | explainable and repeatable; the author can only lower it | asking the model for risk |
| Validator mixes a deterministic matrix and a model verdict | the matrix catches missing tests; the model catches misread requirements | model only |
| Snapshot + Docker for all repo code | the reviews proved the live worktree could fool checks and leak secrets | stripped env vars only (proved insufficient) |
| No JavaScript in the console | strict CSP makes XSS nearly impossible; meta refresh is enough for a live view | an SPA |
| Normalize model output once, at the boundary (`schema.py`) | model output is untrusted input; downstream code stays simple | defensive checks everywhere |
| Keep the folder name `AIfluence` | renaming breaks the VS Code workspace, Claude Code memory and MCP registration | renaming it |

---

## 13. What has been done (history)

1. **Base project (AIfluence):** local design-doc RAG with git-style history and a read-only MCP server.
2. **WEAVE v1 (2026-10-29):** package renamed to `weave`; control plane (policy, gateway, audit), cell
   (orchestrator, six agents, decision log, worktrees, checks), code graph, console, demo repo and specs, offline
   e2e test. First live run: the PVC spec reached G3 in one round for $1.21. That run found a JSON parser bug (the
   model sent a draft and then a correction); fixed.
3. **Visibility and CDC:** agent runs, the event bus (CDC of every audited action), a real Broadcast agent
   (subscriptions, inbox, acks, Haiku judge), graph signatures plus `kg.node.changed`, overlay graphs, the graph
   watcher, `/live`, run pages and authorship. Live run: Broadcast notified the Test agent twice; both were acked.
4. **Startup fix:** the console looked hung on cold start (LlamaIndex was imported eagerly); now imported lazily,
   with a startup line.
5. **Hardening round 1 (independent security and correctness reviews):** fixed Windows path aliasing, search leaks,
   redaction gaps, the audit truncation/rewrite gap (HMAC + anchor), envelope forgery, the G2 bypass, the merge
   conflict mess, unserialized gates, restart re-runs, lost feedback and answers, model-shape crashes, ledger
   overrides, graph ripple, overlay races, O(n^2) parsing, console escaping, the reusable login link and unaudited
   KB actions. Added the Docker sandbox.
6. **Hardening round 2 (fresh reviewer trying to break the fixes):** fixed ignored-file test faking, hidden diffs,
   secrets in test output (clean snapshot), non-ASCII path quoting, more redaction cases, `</conversation>`
   escaping, two report-shape crashes, fail-open sandbox default, MCP filtering and the missing-anchor check. A live
   run exposed the empty-path denial; fixed. Live run: G3 in 196 s, $1.28, checks in Docker, 7/7 requirements met.
7. **UI and human-in-the-loop:** new visual design, "Waiting for you" inbox, decision panels, a human decisions
   record, a plain-English audit timeline with filters, grouped reads; fixed a false injection flag caused by
   WEAVE's own tags.
8. **Honesty pass:** the console label "auto (intent qualifier)" was renamed because no intent qualifier exists.

---

## 14. Roadmap (what to build next, in order)

1. **Intent qualifier.** Embed the spec with the local model, find the nearest past specs (kNN), vote on workload,
   platform and change type, produce a calibrated confidence, and ask the human below a threshold. Store labels from
   G1 approvals so it learns. Replace `cells.route()`.
2. **Model router.** Cheapest tier first; escalate when an output guardrail or the validator fails; track per-model
   failure rate with a circuit breaker; log the routing reason in the audit event.
3. **Semantic cache.** A SQLite table keyed by question embedding + cell + branch + scope, storing the graph node
   ids and signatures each answer cited. Evict on `kg.node.changed` for those nodes (and 1-hop callers). Validate on
   hit (all cited nodes unchanged). Never cache Validator, security or gate verdicts. Audit 1% of hits.
4. **Security Audit agent:** Semgrep, Trivy and Gitleaks in the sandbox, with model triage; may block G3 at high risk.
5. **Mutation testing** in the Validator, to prove tests can fail.
6. **tree-sitter** parsing for more languages and real call resolution.
7. **Production platform swaps:** Postgres (+ pgvector), Temporal, NATS, OPA, LiteLLM, Langfuse, WORM audit storage,
   SSO and roles, a service account, gVisor/Kata sandboxing.
8. **More cells and A2A federation;** Jira/Confluence connectors.
9. **Knowledge Curator** and the eval-gated self-improvement loop.

---

## 15. How to extend

**Add a cell.** Add a `[cells.<id>]` block to `cells.toml` with repo, base branch, scopes, checks, `test_command`,
env and sandbox image (build an image that has that stack's test tools). Run `python -m weave graph <id>`. Check
`/policy` for the effective autonomy.

**Add a tool.**
1. Add the doc line to `TOOL_DOCS` and the implementation to `_execute` in `agents.py`.
2. Give it a level in `policy.toml [autonomy]` and add it to the agents that may use it.
3. If it takes a path, name the argument `path`, so the policy path checks apply.
4. Add a sentence for it in `narrate.TOOL_VERB`.
5. Add tests for allow and deny.

**Add an agent role.**
1. Add the prompt and report schema in `agents.py`.
2. Add a `[agents.<role>]` entry to `policy.toml`.
3. Call `run_agent` from the right orchestrator step.
4. Coerce its report with `schema.report`.
5. Add its name to `narrate.AGENTS` and `live_pages.AGENT_KIND`.
6. Add a fake-model branch in `test_e2e.FakeModel`.

**Add a check.** Append to `results` in `step_checking` with `name`, `ok` and `detail`. Anything that runs repo code
must go through `workspace.run_in_cell`.

**Add an audit event kind.** Call `audit.record(actor, kind, change_id, **data)` *before* the action takes effect,
and add a sentence for it in `narrate.describe`.

---

## 16. Gotchas for developers

- **Windows file encoding.** `pathlib.read_text()`/`write_text()` default to cp1252 and CRLF on Windows. Always pass
  `encoding="utf-8"`, and write bytes when the newline style matters. This corrupted non-ASCII characters and
  doubled line endings once.
- **Shell heredocs mangle backslashes.** `\b` once became a literal backspace byte inside a regex. Write patch
  scripts to a file instead.
- **CSS inside Python strings.** `\2713` is a Python octal escape; write `\\2713`.
- **The login link is single-use.** Restart `python -m weave web` for a new one. Tests share one login.
- **Only one console per port.** A stale process on 8765 answers with old code. Stop it before restarting.
- **Docker must be running** for checks; otherwise they fail closed (by design).
- **Audit records are immutable.** Old events keep whatever they said when written; do not "fix" them in the DB
  (verification will fail, which is the point).
- **Model output is untrusted.** Always pass new model-produced fields through `schema.py` before using them.
- **Never commit or push** unless the owner asks (project rule).
