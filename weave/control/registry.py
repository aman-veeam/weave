"""Agent registry: one agent card per role, built from what WEAVE already enforces.

A card is the answer to "what is this agent, what may it do and how do I know it is the same one as last week?".
It is assembled from policy.toml (level, tools, version), cells.toml (write scope per cell) and the role prompt in
cell/agents.py or cell/intake.py. Nothing is stored: the policy and the prompts stay the single source of truth, so
a card can never disagree with the engine that enforces it.

Cards are for humans (the /registry page, `python -m weave agents`) and for future A2A federation. Agents never
see them. A card's version is "<policy.toml version>+<first 12 hex of sha256 of the role prompt>", so it changes
whenever either one does; sync_versions() writes registry.changed to the audit log when that happens.
"""
import hashlib
import json
import threading

from .. import config, db
from ..cell import agents, broadcast, cells, intake
from . import audit, policy

# What the code cannot tell us: the role's purpose, whether a model or rules decide, and what goes in. The prompt and
# the output keys come from the code itself (a report schema in agents.py, or the keys the caller requires).
ROLES = {
    "spec_analyst": dict(
        role="Spec Analyst", kind="llm", prompt=intake.EXTRACTOR, tier="default", output=("requirements", "acceptance"),
        description="Quarantined extractor: reads the untrusted spec with no tools and drafts the Change Intent Spec.",
        input="the spec text, sentence-numbered, wrapped as untrusted data"),
    "planner": dict(
        role="Planner", kind="llm", prompt=agents.PLAN, schema=agents.PLAN_SCHEMA, tier="default",
        description="Turns the signed CIS into a small task DAG and the interface contracts Development and Test code against.",
        input="the signed CIS, retrieved code context, the cell's write scopes"),
    "development": dict(
        role="Development agent", kind="llm", prompt=agents.DEV, schema=agents.DEV_SCHEMA, tier="default",
        description="Implements one task on the change's feature branch, inside its write scope.",
        input="the signed CIS, its task, the committed decisions, review and check feedback"),
    "test": dict(
        role="Test agent", kind="llm", prompt=agents.TEST, schema=agents.TEST_SCHEMA, tier="default",
        description="Writes tests that encode each acceptance criterion, against the committed interface contracts.",
        input="the signed CIS, its task, the committed decisions"),
    "review": dict(
        role="Code Review agent", kind="llm", prompt=agents.REVIEW, schema=agents.REVIEW_SCHEMA, tier="default",
        description="Comment-only two-pass review of the diff: line review, then design review against the CIS.",
        input="the diff, the CIS, the decision log, the Development handoff"),
    "validator": dict(
        role="Requirements Validator", kind="llm", prompt=agents.VALIDATE, schema=agents.VALIDATE_SCHEMA, tier="default",
        description="Independent check that the code does exactly what the signed CIS says: a verdict per requirement.",
        input="the diff, the CIS, the traceability matrix, the check results"),
    "security": dict(
        role="Security Audit agent", kind="llm", prompt=agents.SECURITY, schema=agents.SECURITY_SCHEMA, tier="default",
        description="Independent audit of the diff for security defects; critical and high findings block G3.",
        input="the diff and the CIS"),
    "broadcast": dict(
        role="Broadcast agent", kind="mixed", prompt=broadcast.JUDGE, tier="small", output=("conflict",),
        description="Keeps running agents consistent: rules route context refreshes, a small model judges decision conflicts.",
        input="events from the bus; a committed and a proposed decision when the rules cannot decide"),
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _required(schema: str) -> list[str]:
    return [k for k, f in agents.REPORTS[schema].model_fields.items() if f.is_required()]


def _card(name: str, prof: dict, pol: dict, all_cells: dict) -> dict:
    info = ROLES.get(name)
    prompt = info["prompt"] if info else ""
    tier = info["tier"] if info else ""
    card = {
        "name": name,
        "role": info["role"] if info else name,
        "description": info["description"] if info else "In policy.toml but not described in weave/control/registry.py.",
        "kind": info["kind"] if info else "unknown",
        "max_level": prof.get("max_level", 0),
        "tools": [{"tool": t, "level": pol["autonomy"].get(t)} for t in prof.get("tools", [])],
        "tier": tier,
        "model": config.MODEL_TIERS.get(tier, ""),
        "router_start_tier": pol.get("router", {}).get("start", {}).get(name, ""),
        "write_scope": {cid: c["scope"].get(name, []) for cid, c in all_cells.items()},
        "input": info["input"] if info else "",
        "output": (list(info.get("output") or _required(info["schema"]))) if info else [],
        "prompt_sha256": _sha(prompt) if prompt else "",
    }
    if name == "planner":
        card["tier_by_risk"] = {r: p.get("plan_tier", "default") for r, p in pol["risk"].items()}
    card["version"] = f"{pol.get('version', '')}+{card['prompt_sha256'][:12]}"
    return card


def cards() -> list[dict]:
    pol, all_cells = policy.rules(), cells.all_cells()
    return [_card(name, prof, pol, all_cells) for name, prof in pol["agents"].items()]


def as_text(c: dict) -> str:
    tools = ", ".join("%s(L%s)" % (t["tool"], t["level"]) for t in c["tools"]) or "none"
    scope = "; ".join("%s: %s" % (cid, ", ".join(s)) for cid, s in c["write_scope"].items() if s) or "nothing"
    lines = [f"{c['name']}  {c['role']} ({c['kind']})  v{c['version']}", "  " + c["description"],
             f"  L{c['max_level']}, model tier {c['tier'] or '-'}, router start {c['router_start_tier'] or '-'}",
             "  takes: " + (c["input"] or "-"), "  returns: " + (", ".join(c["output"]) or "-"), "  tools: " + tools,
             "  may write: " + scope]
    return "\n".join(lines)


_lock = threading.Lock()


def sync_versions() -> list[dict]:
    """The current cards. Writes registry.changed to the audit log when any version differs from the last recorded one."""
    now = cards()
    versions = {c["name"]: c["version"] for c in now}
    with _lock:
        before = json.loads(db.setting("registry_versions", "{}"))
        if versions != before:
            audit.record("registry", "registry.changed", "",
                         added=sorted(versions.keys() - before.keys()), removed=sorted(before.keys() - versions.keys()),
                         changed={n: {"from": before[n], "to": v} for n, v in versions.items() if n in before and before[n] != v})
            db.set_setting("registry_versions", json.dumps(versions, sort_keys=True))
    return now
