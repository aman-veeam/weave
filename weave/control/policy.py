"""Policy engine. Decides allow/deny for every tool call; the agent never sees or edits the rules.

Every decision names the rule that made it, so the audit log can answer "why was this blocked?".

Two engines decide the same way (WEAVE_POLICY_ENGINE): the Python rules below, and OPA running policy/weave.rego
(control/opa.py). Python always does what needs the database or the OS; tests/test_opa_parity.py keeps them identical.
"""
import os
import re
import tomllib
from dataclasses import dataclass
from functools import lru_cache

from .. import config, db


@dataclass
class Decision:
    allowed: bool
    rule: str
    reason: str = ""
    engine: str = "python"


@lru_cache(maxsize=1)
def _load(mtime: float):
    with open(config.POLICY_FILE, "rb") as f:
        return tomllib.load(f)


def rules() -> dict:
    return _load(config.POLICY_FILE.stat().st_mtime)


@lru_cache(maxsize=512)
def _glob_re(pattern: str):
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


CASE_INSENSITIVE = os.name == "nt"  # NTFS: ".GIT" is ".git", "src/.ENV" is "src/.env"
RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}


def matches(path: str, patterns) -> bool:
    if CASE_INSENSITIVE:
        return any(_glob_re(p.lower()).match(path.lower()) for p in patterns)
    return any(_glob_re(p).match(path) for p in patterns)


def clean_path(path) -> str | None:
    """Repo-relative POSIX path, or None if it could leave the repo or mean something else on disk.

    Rejected: absolute and drive paths, "..", ":" (NTFS alternate data streams), segments ending in "." or " "
    (Windows strips them, so "src/.env." would write ".env" past the deny list), control characters and Windows
    device names (con, nul, com1, ...) and 8.3 short names (SECRE~1)."""
    if not isinstance(path, str) or any(ord(ch) < 32 for ch in path):
        return None
    if not path.strip():
        return "."  # "" means the repository root (list_files); it matches no write scope
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    if not p or p == ".":
        return "."
    if p.startswith("/") or ":" in p:
        return None
    for part in p.split("/"):
        if part in ("", "..") or (part != "." and part[-1] in ". ") or part.split(".")[0].lower() in RESERVED:
            return None
        if re.search(r"~\d", part):  # 8.3 short name (SECRET~1) could alias a denied directory
            return None
    return p


def effective_level(agent: str, change: dict, cell: dict) -> int:
    prof = rules()["agents"].get(agent, {})
    return min(prof.get("max_level", 0), change.get("ceiling", 0), cell.get("max_level", 0))


def hidden(path: str) -> bool:
    """True for paths no agent may see in listings or search results (deny + restricted lists)."""
    pol = rules()["paths"]
    return matches(path, pol["deny"]) or matches(path, pol["restricted"])


def lease_key(path: str) -> str:
    return path.lower() if CASE_INSENSITIVE else path


def risk_profile(risk: str) -> dict:
    return rules()["risk"][risk]


def killed(change_id: str) -> str:
    """Non-empty reason when the kill switch is on for everything or for this change."""
    if db.setting("kill_all") == "1":
        return "global kill switch is on"
    r = db.one("SELECT killed FROM changes WHERE id=?", (change_id,))
    return "this change was killed by an admin" if r and r["killed"] else ""


def check(agent: str, tool: str, args: dict, change: dict, cell: dict) -> Decision:
    if config.POLICY_ENGINE == "opa":
        from . import opa  # opa.py builds on this module
        return opa.check(agent, tool, args, change, cell)
    return _check_python(agent, tool, args, change, cell)


def _check_python(agent: str, tool: str, args: dict, change: dict, cell: dict) -> Decision:
    pol = rules()
    why = killed(change["id"])
    if why:
        return Decision(False, "kill.switch", why)
    prof = pol["agents"].get(agent)
    if prof is None or tool not in prof.get("tools", []):
        return Decision(False, "tool.allowlist", f"{agent} is not allowed to use {tool}")
    need = pol["autonomy"].get(tool)
    if need is None:
        return Decision(False, "tool.unknown", f"no autonomy level defined for {tool}")
    level = effective_level(agent, change, cell)
    if need > level:
        return Decision(False, "autonomy.ceiling", f"{tool} needs L{need}; {agent} runs at L{level} for this change")
    if "path" in args:
        p = clean_path(args["path"])
        if p is None:
            return Decision(False, "scope.escape", "path must be relative and stay inside the repository")
        if matches(p, pol["paths"]["deny"]):
            return Decision(False, "scope.deny", f"{p} is on the deny list")
        if matches(p, pol["paths"]["restricted"]):
            return Decision(False, "data.restricted", f"{p} is security-restricted and cannot go to an external model")
        if tool in ("write_file", "replace_in_file"):
            scope = cell.get("scope", {}).get(agent, [])
            if not matches(p, scope):
                return Decision(False, "scope.write", f"{agent} may only write {', '.join(scope) or 'nothing'} in this cell")
            if matches(p, pol["paths"]["dependency_files"]):
                return Decision(False, "supply_chain.dependency", "dependency changes need Security Audit approval")
    return Decision(True, "allow", f"L{need} <= L{level}")
