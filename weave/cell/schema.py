"""Strict shapes for model-produced records. Model output is untrusted input: it is coerced here, once, at the
boundary, so everything downstream (orchestrator, validator, console) can rely on the fields existing."""
import re

CHANGE_TYPES = ("feature", "bugfix", "refactor", "perf", "security")
MAX_ITEMS = 50


def _s(v, limit: int = 2000) -> str:
    if v is None or isinstance(v, (dict, list)):
        return ""
    return str(v).strip()[:limit]


def _strs(v, limit: int = 500) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    return [s for s in (_s(x, limit) for x in v[:MAX_ITEMS]) if s]


def _as_list(v) -> list:
    return v[:MAX_ITEMS] if isinstance(v, list) else []


def _texts(v) -> list[dict]:
    out = []
    for x in (v if isinstance(v, list) else [])[:MAX_ITEMS]:
        if isinstance(x, str):
            x = {"text": x}
        if isinstance(x, dict) and _s(x.get("text")):
            out.append({"text": _s(x["text"]), "source": _strs(x.get("source"), 20)})
    return out


QUESTION_KINDS = ("question", "decision")


def questions(v) -> list[dict]:
    """Open questions for the author, each with an id the answer form and the next draft refer to.
    A bare string (older drafts, sloppy models) becomes a question with no options."""
    out = []
    for q in (v if isinstance(v, list) else [v] if isinstance(v, str) else [])[:MAX_ITEMS]:
        if isinstance(q, str):
            q = {"text": q}
        if not isinstance(q, dict):
            continue
        text = _s(q.get("text") or q.get("question"), 600)
        if not text:
            continue
        kind = _s(q.get("kind"), 20).lower()
        options = list(dict.fromkeys(_strs(q.get("options"), 200)))[:6]
        out.append({"id": f"Q{len(out) + 1}", "text": text, "why": _s(q.get("why"), 600),
                    "kind": kind if kind in QUESTION_KINDS else ("decision" if options else "question"),
                    "options": options, "source": _strs(q.get("source"), 20)})
    return out


def cis(raw: dict) -> dict:
    reqs, seen = [], set()
    for r in (raw.get("requirements") if isinstance(raw.get("requirements"), list) else [])[:MAX_ITEMS]:
        if isinstance(r, str):
            r = {"text": r}
        if not isinstance(r, dict) or not _s(r.get("text")):
            continue
        rid = _s(r.get("id"), 20)
        if not re.fullmatch(r"R\d{1,3}", rid) or rid in seen:  # missing, malformed or duplicate: next free number
            n = len(reqs) + 1
            while f"R{n}" in seen:
                n += 1
            rid = f"R{n}"
        seen.add(rid)
        reqs.append({"id": rid, "text": _s(r["text"]), "must": r.get("must", True) is not False,
                     "source": _strs(r.get("source"), 20), "verify": "human" if r.get("verify") == "human" else "agent",
                     "how": _s(r.get("how"), 600) if r.get("verify") == "human" else ""})
    acc = []
    for a in (raw.get("acceptance") if isinstance(raw.get("acceptance"), list) else [])[:MAX_ITEMS]:
        if isinstance(a, dict) and (_s(a.get("then")) or _s(a.get("when"))):
            acc.append({"requirement": _s(a.get("requirement"), 20), "given": _s(a.get("given")), "when": _s(a.get("when")),
                        "then": _s(a.get("then")), "source": _strs(a.get("source"), 20)})
    ctype = _s(raw.get("change_type"), 20).lower()
    return {"title": _s(raw.get("title"), 120), "workload": _s(raw.get("workload"), 80),
            "platform": _s(raw.get("platform"), 80), "feature": _s(raw.get("feature"), 300),
            "change_type": ctype if ctype in CHANGE_TYPES else "feature", "requirements": reqs, "acceptance": acc,
            "constraints": _texts(raw.get("constraints")), "out_of_scope": _texts(raw.get("out_of_scope")),
            "entities": _strs(raw.get("entities"), 200), "questions": questions(raw.get("questions")),
            "notes": _strs(raw.get("notes"), 600), "warnings": _strs(raw.get("warnings"), 600)}


def plan(raw: dict) -> dict:
    tasks = []
    for i, t in enumerate((raw.get("tasks") if isinstance(raw.get("tasks"), list) else [])[:20], 1):
        if not isinstance(t, dict) or t.get("agent") not in ("development", "test"):
            continue
        tasks.append({"id": _s(t.get("id"), 20) or f"T{i}", "agent": t["agent"], "title": _s(t.get("title"), 300),
                      "files": _strs(t.get("files"), 300), "requirements": _strs(t.get("requirements"), 20),
                      "depends_on": _strs(t.get("depends_on"), 20)})
    contracts = []
    for c in (raw.get("contracts") if isinstance(raw.get("contracts"), list) else [])[:MAX_ITEMS]:
        if isinstance(c, str):
            c = {"signature": c}
        if isinstance(c, dict) and (_s(c.get("signature")) or _s(c.get("name"))):
            contracts.append({"name": _s(c.get("name"), 200) or _s(c.get("signature"), 80), "signature": _s(c.get("signature")),
                              "semantics": _s(c.get("semantics"))})
    return {"tasks": tasks, "contracts": contracts, "design_notes": _s(raw.get("design_notes"), 5000),
            "risks": _strs(raw.get("risks"), 600)}


def report(raw: dict, list_keys=(), dict_keys=(), str_keys=()) -> dict:
    """Agent finish reports: keep what the model sent, but force the keys downstream code iterates over."""
    out = dict(raw)
    for k in str_keys:  # lists rendered or joined as text: every item becomes a string
        out[k] = [_s(x, 600) if not isinstance(x, (dict, list)) else _s(str(x), 600) for x in _as_list(out.get(k))]
        out[k] = [x for x in out[k] if x]
    for k in list_keys:
        out[k] = [x for x in out.get(k, []) if isinstance(x, (dict, str))] if isinstance(out.get(k), list) else []
    for k in dict_keys:
        out[k] = out[k] if isinstance(out.get(k), dict) else {}
    return out
