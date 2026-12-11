"""Intent qualifier: which cell does this spec belong to, and how sure are we?

It replaces plain name matching (cells.route) with three signals combined into one explainable weighted score per
cell, no training step:
  - profile: cosine similarity of the CIS (title, feature, requirements) to a text built for each cell from
    cells.toml (workload, platform, description, public API, write scopes) and its repo (top-level names, README);
  - history: a similarity-weighted vote of the top-k nearest signed past changes, each labelled by its cell;
  - analyst: the Spec Analyst's own workload/platform guess, read through the existing name match (cells.route).
The margin between the two best cells is the confidence. Below `min_margin` there is no pick (qualify returns None)
and the author chooses the cell, as when routing failed before. Weights and thresholds live in policy.toml [intent].

The rules around it:
  - a cell the author chose at submit always wins; nothing is scored;
  - without embeddings (RAG off, Postgres or models missing) the answer is the old name match;
  - risk_hint is an early signal shown at G1 (security words, public API named, change type). It never replaces
    intake.classify_risk, which reads the code graph and stays the authority.
Every qualification is audited as intent.qualified and stored in cis["intent"].
"""
import json
import math
import re
from pathlib import Path

from .. import db
from ..control import audit, policy
from . import cells

HISTORY_LIMIT = 40   # most recent signed changes used as the labelled history (each new text embeds once, on CPU)
EMBED_CHARS = 800    # embedding input per text; the first embedding of each text runs on CPU, later ones are cached
README_LINES = 6

SECURITY_WORDS = re.compile(r"\b(?:auth\w*|password\w*|credential\w*|secret\w*|token\w*|crypt\w*|encrypt\w*|decrypt\w*|"
                            r"permission\w*|rbac|certificate\w*|tls|ssl|oauth|oidc|jwt|vulnerab\w*|cve-\d+|injection|"
                            r"sanitiz\w*|xss|csrf)\b", re.I)


class Unavailable(Exception):
    pass


def embed(texts: list[str]) -> list[list[float]]:
    """Vectors from the knowledge service's embedder, cached in Postgres by text hash. Raises when unavailable."""
    from ..rag.embedding_cache import EmbeddingCache, content_hash  # heavy import, loaded on first use
    from ..rag.integration import knowledge
    k = knowledge()
    svc = k.service if k.enabled else None
    if svc is None:
        raise Unavailable("the knowledge service is off or unreachable")
    model_id, cache = svc.embedder.model_id, EmbeddingCache(svc.db)
    texts = [t[:EMBED_CHARS] for t in texts]
    have = cache.get_many(model_id, [content_hash(t) for t in texts])
    missing = sorted({t for t in texts if content_hash(t) not in have})
    if missing:
        fresh = dict(zip((content_hash(t) for t in missing), svc.embedder.embed_texts(missing)))
        cache.put_many(model_id, fresh)
        have.update(fresh)
    return [have[content_hash(t)] for t in texts]


def _settings() -> dict:
    return policy.rules().get("intent", {})


def _cosine(a: list[float], b: list[float]) -> float:
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    return max(0.0, sum(x * y for x, y in zip(a, b)) / (na * nb)) if na and nb else 0.0


def cis_text(title: str, cis: dict) -> str:
    reqs = " ".join(str(r.get("text", "")) for r in cis.get("requirements", []) if isinstance(r, dict))
    return f"{title}\n{cis.get('feature', '')}\n{reqs}".strip()


def profile_text(cell: dict) -> str:
    """What a cell is about: its catalog entry plus what its repo looks like."""
    parts = [f"{cell['id']}. Workload: {cell['workload']}. Platform: {cell['platform']}."]
    if cell.get("description"):
        parts.append(str(cell["description"]))
    if cell.get("public_api"):
        parts.append("Public API: " + ", ".join(cell["public_api"]))
    scopes = sorted({g for globs in cell.get("scope", {}).values() for g in globs})
    if scopes:
        parts.append("Code and tests live in: " + ", ".join(scopes))
    repo = Path(cell["repo"])
    try:
        names = sorted(f"{p.name}/" if p.is_dir() else p.name for p in repo.iterdir()
                       if not p.name.startswith(".") and not policy.hidden(p.name))
        if names:
            parts.append("Top level: " + ", ".join(names))
        readme = next((p for p in sorted(repo.iterdir()) if p.is_file() and p.name.lower().startswith("readme")), None)
        if readme:
            lines = [ln.strip() for ln in readme.read_text("utf-8-sig", "replace").splitlines() if ln.strip()]
            parts.append(" ".join(lines[:README_LINES])[:400])
    except OSError:
        pass  # a cell whose repo is not cloned yet is described by its catalog entry alone
    return "\n".join(parts)


def _history(change_id: str, known: dict) -> list[tuple[str, str]]:
    """(cell, text) of the latest signed changes: the labelled examples for the kNN vote."""
    out = []
    for r in db.rows("SELECT cell, title, cis FROM changes WHERE cis_hash != '' AND cell != '' AND id != ? "
                     "ORDER BY created DESC LIMIT ?", (change_id, HISTORY_LIMIT)):
        if r["cell"] in known:
            out.append((r["cell"], cis_text(r["title"], json.loads(r["cis"]))))
    return out


def risk_hint(cell: dict, cis: dict, title: str) -> tuple[str, list[str]]:
    """Early, rough risk from the spec's own words. The graph-based classify_risk decides the real class."""
    text = " ".join([title, str(cis.get("feature", "")), *(str(r.get("text", "")) for r in cis.get("requirements", [])),
                     *(str(c.get("text", "")) for c in cis.get("constraints", [])),
                     *map(str, cis.get("entities", []))])
    words = sorted({w.lower() for w in SECURITY_WORDS.findall(text)})
    api = [p for p in cell.get("public_api", [])
           if "*" not in Path(p).name and (p.lower() in text.lower() or Path(p).name.lower() in text.lower())]
    why = []
    if cis.get("change_type") == "security":
        why.append("it is a security change")
    if api:
        why.append("it names public API " + ", ".join(api))
    if why or len(words) >= 2:
        if words:
            why.append("security words: " + ", ".join(words[:5]))
        return "high", why
    if words:
        return "medium", ["security word: " + words[0]]
    if cis.get("change_type") == "feature" or len(cis.get("requirements", [])) > 5:
        return "medium", ["a feature or a long list of requirements"]
    return "low", ["no security words, no public API named"]


def _result(change: dict, cell_id: str | None, cis: dict, method: str, scores=None, margin=None, confidence=None) -> dict:
    hint, why = risk_hint(cells.get(cell_id), cis, cis.get("title") or change["title"]) if cell_id else (None, [])
    return {"cell": cell_id, "scores": scores or {}, "margin": margin, "confidence": confidence, "method": method,
            "risk_hint": hint, "risk_hint_why": why}


def qualify(change: dict, cis: dict) -> dict | None:
    """The cell for this change, or None when there is no confident pick (the author chooses one)."""
    known = cells.all_cells()
    prior = (change.get("cis") or {}).get("intent") or {}
    # change["cell"] is the author's pick, unless an earlier qualification put it there (a redraft re-qualifies).
    human = change["cell"] and (prior.get("method", "human") == "human" or prior.get("cell") != change["cell"])
    if human:
        out = _result(change, change["cell"], cis, "human")
    elif len(known) == 1:
        out = _result(change, next(iter(known)), cis, "single-cell")
    else:
        out = _scored(change, cis, known)
    audit.record("spec_analyst", "intent.qualified", change["id"], **out)
    return out if out["cell"] else None  # no pick: the author chooses the cell


def _scored(change: dict, cis: dict, known: dict) -> dict:
    cfg = _settings()
    workload, platform = cis.get("workload", ""), cis.get("platform", "")
    by_name = cells.route(workload, platform)  # the analyst's guess, through the old name match
    try:
        ids = list(known)
        past = _history(change["id"], known)
        vecs = embed([cis_text(cis.get("title") or change["title"], cis)] + [profile_text(known[c]) for c in ids]
                     + [t for _, t in past])
    except Exception:  # noqa: BLE001 - no embeddings: fall back to the name match, never block intake
        return _result(change, by_name, cis, "name-match")
    query, profiles, examples = vecs[0], dict(zip(ids, vecs[1 : 1 + len(ids)])), vecs[1 + len(ids):]

    nearest = sorted(((_cosine(query, v), c) for v, (c, _) in zip(examples, past)), reverse=True)[: int(cfg["top_k"])]
    use_history = len(past) >= int(cfg["min_history"]) and sum(s for s, _ in nearest) > 0
    weights = {"profile": float(cfg["profile_weight"]), "analyst": float(cfg["analyst_weight"]),
               "history": float(cfg["history_weight"]) if use_history else 0.0}
    scores = {}
    for c in ids:
        parts = {"profile": _cosine(query, profiles[c]), "analyst": 1.0 if c == by_name else 0.0,
                 "history": sum(s for s, label in nearest if label == c) / sum(s for s, _ in nearest) if use_history else 0.0}
        total = sum(weights[k] * v for k, v in parts.items()) / sum(weights.values())
        scores[c] = {"total": round(total, 3), **{k: round(v, 3) for k, v in parts.items()}}
    ranked = sorted(ids, key=lambda c: scores[c]["total"], reverse=True)
    best, second = scores[ranked[0]]["total"], scores[ranked[1]]["total"]
    margin = round(best - second, 3)
    method = "history+profile" if use_history else "profile"
    if margin < float(cfg["min_margin"]):
        return _result(change, None, cis, method, scores, margin)
    return _result(change, ranked[0], cis, method, scores, margin, round(best / (best + second), 3))
