import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # project folder: holds policy.toml, cells.toml, demo/
# Kept outside OneDrive on purpose so specs, code and traces are not synced to the cloud by accident.
DATA = Path(os.environ.get("WEAVE_HOME") or (r"C:\weave-data" if os.name == "nt" else Path.home() / ".weave"))
DB_FILE = DATA / "weave.db"          # control plane: changes, audit chain, traces, decisions, code graph
WORKTREES = DATA / "worktrees"       # one git worktree per change, never the developer's checkout
REPOS = DATA / "repos"               # demo repos created by `python -m weave demo-init`
# Audit HMAC key and head anchor live OUTSIDE the data folder, so a copy or edit of the database cannot forge them.
KEYS = Path(os.environ.get("WEAVE_KEYS") or (Path(os.environ.get("LOCALAPPDATA", Path.home())) / "weave-keys"))
POLICY_FILE = Path(os.environ.get("WEAVE_POLICY") or ROOT / "policy.toml")
CELLS_FILE = Path(os.environ.get("WEAVE_CELLS") or ROOT / "cells.toml")
# Policy engine: "python" (weave/control/policy.py, default, works offline) or "opa" (production: policy/weave.rego on the
# OPA server from docker-compose.yml; if OPA is unreachable every tool call is denied). Both read policy.toml.
POLICY_ENGINE = os.environ.get("WEAVE_POLICY_ENGINE", "python").strip().lower()
if POLICY_ENGINE not in ("python", "opa"):
    raise ValueError(f"WEAVE_POLICY_ENGINE must be 'python' or 'opa', not {POLICY_ENGINE!r}")
OPA_URL = os.environ.get("WEAVE_OPA_URL", "http://127.0.0.1:8181")
OPA_TIMEOUT_S = 2

# Knowledge service (design-doc RAG, formerly AIfluence)
KNOWLEDGE = DATA / "knowledge"
BLOBS = KNOWLEDGE / "blobs"
VECTORS = KNOWLEDGE / "vectors"
MODELS = Path(os.environ.get("WEAVE_MODELS") or KNOWLEDGE / "models")  # an image bakes them outside WEAVE_HOME
KB_DB_FILE = KNOWLEDGE / "knowledge.db"

MAX_UPLOAD = 10 * 1024 * 1024
MAX_UNZIPPED = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
PDF_MAX_PAGES = 300
PDF_MAX_CHARS = 3_000_000
PDF_TIMEOUT_S = 90
EMBED_MODEL = "BAAI/bge-small-en-v1.5"
CHUNK_TOKENS = 256  # tuned: finds facts buried in long sections better than 384/512 (4/4 vs 3/4 needles)
CHUNK_OVERLAP = 32
RERANK_MODEL = "Xenova/ms-marco-MiniLM-L-12-v2"
POOL = 12  # candidates per retriever before re-ranking; 8 to 40 made no difference in tests
# Re-ranker scores below this mean "the docs do not cover this". Measured on 47 answerable questions (lowest hit
# -4.1) and 14 unanswerable ones (6 clearly off-topic scored -10 or lower; same-domain ones scored -3.5 to 5.3 and
# cannot be separated by score alone). Tied to RERANK_MODEL, so re-measure if the model changes.
MIN_SCORE = float(os.environ.get("WEAVE_MIN_SCORE", "-6"))
STRONG_SCORE = 2.0  # shown to the agent as "strong"; below it the agent is told to verify the passage

# AI gateway. Backend "claude-cli" runs `claude -p` with every tool disabled (uses the developer's Claude Code
# login, no API key); "anthropic" uses the SDK (ANTHROPIC_API_KEY or an `ant auth login` profile).
BACKEND = os.environ.get("WEAVE_BACKEND") or ("anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "claude-cli")
MODEL_TIERS = {"small": "claude-haiku-5-5", "default": "claude-sonnet-5-5", "high": "claude-opus-5-5"}
PRICES = {  # USD per million tokens (input, output), list price Oct 2026
    "claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0)}
MODEL_TIMEOUT_S = 600
# Agent loop: "deep" (Deep Agents, default) or "classic" (JSON actions). Both run on either backend; "deep" gets
# native tool calls and prompt caching only with "anthropic". The demo backend scripts JSON actions and has no tool
# calling, so it defaults to "classic".
AGENT_RUNTIME = os.environ.get("WEAVE_AGENT_RUNTIME") or ("classic" if BACKEND == "demo" else "deep")
MAX_REVIEW_ROUNDS = 3       # review loop: rounds before the loop asks itself whether to go on
AUTO_EXTRA_ROUNDS = 3       # more rounds it takes on its own while each one improves on the last; then a human decides
AGENT_MAX_STEPS = 30        # model turns per agent task
MAX_PARALLEL_TASKS = 3      # Development tasks of one plan wave that run at the same time
# Context an agent keeps before its history is summarized (Deep Agents runtime, at 85% of this). Every step re-sends
# the history, so without it a planner reading code re-sent ~200k tokens a step (~$0.9) and spent a change's budget.
AGENT_CONTEXT_TOKENS = 80000
MAX_CHANGE_BUDGET = float(os.environ.get("WEAVE_MAX_CHANGE_BUDGET", "100"))  # highest budget a human can set (USD)
AGENT_WRAP_UP_BUDGET = 0.4  # when less than this share of the change's budget is left, the agent is told to finish
AGENT_WRAP_UP_STEPS = 5     # ...and also when this few steps are left
PR_STALE_DAYS = 7           # an open GitHub PR with no activity this long gets a note and an audit event
CHECK_TIMEOUT_S = 300
TOOL_OUTPUT_CHARS = 12000   # tool results are cut to this before going back to the model

# Knowledge service (RAG over the source repos) for agents, intake and merges. WEAVE_RAG=0 turns it off; if
# Postgres or the models are missing it turns itself off and agents work without retrieved context.
RAG_ENABLED = os.environ.get("WEAVE_RAG", "1") != "0"
RAG_CONTEXT_TOKENS = 1500    # retrieved context put in front of each agent task (Qwen tokens)
RAG_RETRY_S = 60             # after a failure, how long before trying to connect again

# Local-only after install: no model download and no telemetry, except via `fetch-models`.
if not os.environ.get("WEAVE_ALLOW_DOWNLOAD"):
    os.environ["HF_HUB_OFFLINE"] = "1"
os.environ.update({"HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1", "ANONYMIZED_TELEMETRY": "False"})
