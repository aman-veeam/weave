"""OPA policy engine client: policy.toml and the per-call facts go in, the Rego decision (policy/weave.rego) comes out.

policy.toml stays the one source of truth. Its content is pushed to OPA as data (PUT /v1/data/weave) whenever the
file's mtime changes, and again if OPA reports it lost the data (a restart). Python still does what needs the
database or the OS and hands the result to Rego as plain input: the kill flag, the cleaned path (None = it could
leave the repository), the autonomy ceilings, the cell's write scope, and Windows case folding (path and patterns are
lower-cased before they are sent).

Fails closed: if OPA cannot be reached or answers nonsense, the call is denied with rule opa.unavailable.
"""
import http.client
import json
import threading
from urllib.parse import urlsplit

from .. import config
from . import policy

_lock = threading.Lock()
_local = threading.local()  # one keep-alive connection per thread: a new TCP connection per tool call is slow on Windows
_pushed = None  # (policy.toml mtime, case folding) of the data OPA holds


def _request(method: str, path: str, body=None):
    """One JSON call to OPA. http.client never uses HTTP_PROXY, so a corporate proxy cannot see the policy traffic."""
    for attempt in (1, 2):
        conn = getattr(_local, "conn", None)
        if conn is None or _local.url != config.OPA_URL:
            if conn:
                conn.close()
            u = urlsplit(config.OPA_URL)
            conn = _local.conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=config.OPA_TIMEOUT_S)
            _local.url = config.OPA_URL
        reused = conn.sock is not None
        try:
            conn.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read()
        except (http.client.HTTPException, OSError):
            conn.close()
            _local.conn = None
            if attempt == 2 or not reused:
                raise
            continue  # a kept-alive socket may have gone stale: retry once on a new one
        if resp.status >= 300:
            raise OSError(f"OPA answered HTTP {resp.status}")
        return json.loads(raw) if raw else {}


def _fold(text):
    return text.lower() if policy.CASE_INSENSITIVE and isinstance(text, str) else text


def _data() -> dict:
    data = dict(policy.rules())
    data["paths"] = {k: [_fold(p) for p in v] for k, v in data["paths"].items()}
    return data


def sync(force: bool = False) -> str:
    """Push policy.toml to OPA if it changed since the last push. Returns the policy version OPA now holds."""
    global _pushed
    key = (config.POLICY_FILE.stat().st_mtime, policy.CASE_INSENSITIVE)
    with _lock:
        if force or key != _pushed:
            _request("PUT", "/v1/data/weave", _data())
            _pushed = key
    return policy.rules().get("version", "")


def _decide(inp: dict) -> dict:
    return _request("POST", "/v1/data/weave/authz/decision", {"input": inp})["result"]


def check(agent: str, tool: str, args: dict, change: dict, cell: dict) -> policy.Decision:
    inp = {"agent": agent, "tool": tool, "killed": policy.killed(change["id"]), "ceiling": change.get("ceiling", 0),
           "cell_max": cell.get("max_level", 0), "has_path": "path" in args, "path": None, "scope": []}
    if inp["has_path"]:
        inp["path"] = _fold(policy.clean_path(args["path"]))
        inp["scope"] = [_fold(s) for s in cell.get("scope", {}).get(agent, [])]
    try:
        sync()
        out = _decide(inp)
        if out["rule"] == "opa.no_data":  # OPA restarted and lost the data: push once more
            sync(force=True)
            out = _decide(inp)
        return policy.Decision(out["allowed"] is True, str(out["rule"]), str(out["reason"]), engine="opa")
    except (OSError, ValueError, KeyError, TypeError) as ex:
        return policy.Decision(False, "opa.unavailable", f"the policy engine did not answer ({type(ex).__name__}: {ex})",
                               engine="opa")


def status() -> str:
    """One line for `python -m weave opa-sync`: reachability, whether the Rego is loaded, and the data version."""
    try:
        want = sync(force=True)
        policies = _request("GET", "/v1/policies").get("result", [])
        loaded = any("package weave.authz" in p.get("raw", "") for p in policies)
        have = _request("GET", "/v1/data/weave/version").get("result", "")
    except (OSError, ValueError) as ex:
        return f"OPA at {config.OPA_URL} is NOT reachable ({type(ex).__name__}: {ex}); with WEAVE_POLICY_ENGINE=opa every tool call is denied"
    return (f"OPA at {config.OPA_URL}: reachable, Rego {'loaded' if loaded else 'NOT loaded (is ./policy mounted?)'}, "
            f"policy.toml version {have} pushed ({'in sync' if have == want else 'MISMATCH with ' + want}); "
            f"engine for this process: {config.POLICY_ENGINE}")
