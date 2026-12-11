"""Admin replay: send a stored model call again, on a chosen tier, and compare the two answers.

Why: when an agent decides something odd, the first question is "would it do that again, and would a bigger model?".
The replay re-sends the stored system prompt and messages, which were already redacted when they were stored, through
gateway.call, so the kill switch, budget, redaction, output scan, trace and audit all apply. The agent name is
admin_replay and the cost is charged to the same change. A replay only asks for text: it never runs a tool and never
changes the change's state. The new trace carries replay_of, the id of the call it repeats.
"""
import difflib
import json
import re
import uuid

from fastapi import Form, HTTPException
from fastapi.responses import RedirectResponse

from . import config, db
from .cell import orchestrator
from .control import audit, gateway, policy
from .web import _csrf, _error, _mac, app, e

TID = re.compile(r"^[0-9a-f]{16}$")


class ReplayError(Exception):
    """Safe-to-show reason a replay was refused."""


def _trace(tid: str) -> dict:
    t = db.one("SELECT * FROM traces WHERE id=?", (tid,)) if TID.match(tid) else None
    if not t:
        raise HTTPException(404)
    return t


def tier_of(model: str) -> str:
    return next((t for t, m in config.MODEL_TIERS.items() if m == model), "default")


def run(tid: str, tier: str = "") -> str:
    """Replay one stored call and return the new trace id."""
    t = _trace(tid)
    tier = tier or tier_of(t["model"])
    if tier not in config.MODEL_TIERS:
        raise ReplayError(f"unknown model tier {tier}")
    why = policy.killed(t["change_id"])
    if why:
        raise ReplayError(f"not replayed: {why}")
    if (db.one("SELECT paused FROM changes WHERE id=?", (t["change_id"],)) or {}).get("paused"):
        raise ReplayError("this change is paused; resume it first (a paused change blocks every model call)")
    messages = json.loads(t["prompt"])
    if not all(isinstance(m.get("content"), str) for m in messages):
        raise ReplayError("this call used native tool blocks; only plain text conversations can be replayed")
    audit.record(orchestrator.human(), "admin.replay", t["change_id"], trace=tid, agent=t["agent"], tier=tier,
                 model=config.MODEL_TIERS[tier])
    tag = uuid.uuid4().hex[:12]  # run id on the new trace: the one reliable way to find it again, whatever else runs meanwhile
    gateway.call(t["change_id"], "admin_replay", t["system"], messages, tier, run_id=tag)
    new = db.one("SELECT id FROM traces WHERE run_id=?", (tag,))["id"]
    db.run("UPDATE traces SET replay_of=? WHERE id=?", (tid, new))
    return new


def _line_diff(a: str, b: str) -> str:
    lines = list(difflib.unified_diff(a.splitlines(), b.splitlines(), "original", "replay", lineterm="", n=2))
    if not lines:
        return '<p class="muted">The two completions are identical.</p>'
    rows = "".join(f'<div class="{"add" if l[0] == "+" else "del" if l[0] == "-" else ""}"><pre>{e(l)}</pre></div>'
                   if i > 1 else f'<div><pre>{e(l)}</pre></div>' for i, l in enumerate(lines))  # first two lines are headers
    return f'<div class="diff">{rows}</div>'


def panel(t: dict) -> str:
    """HTML for the bottom of /trace/<id>: the replay form, the replays of this call, or the comparison if it is one."""
    form = (f'<form method="post" action="/trace/{t["id"]}/replay"><input type="hidden" name="csrf" value="{_mac("csrf")}">'
            f'<label>Model tier <select name="tier"><option value="">same as this call ({e(tier_of(t["model"]))})</option>'
            + "".join(f'<option value="{e(k)}">{e(k)} ({e(m)})</option>' for k, m in config.MODEL_TIERS.items()) +
            '</select></label> <button class="primary">Replay</button></form>'
            '<p class="muted small">Sends the stored (already redacted) prompt again. No tools run and the change keeps its '
            'state; the cost is charged to the change and the replay is audited.</p>')
    out = f'<div class="card"><h3>Replay</h3>{form}</div>'
    if t["replay_of"]:
        o = db.one("SELECT * FROM traces WHERE id=?", (t["replay_of"],))
        if o:
            out += (f'<div class="card"><h3>Replay of <a href="/trace/{o["id"]}">{o["id"]}</a></h3><p class="muted">'
                    f'{e(o["model"])} (original) against {e(t["model"])} (replay)</p><div class="cols">'
                    f'<div><h4>original completion</h4><pre class="code">{e(o["completion"])}</pre></div>'
                    f'<div><h4>replayed completion</h4><pre class="code">{e(t["completion"])}</pre></div></div>'
                    f'<h4>Line diff</h4>{_line_diff(o["completion"], t["completion"])}</div>')
    reps = db.rows("SELECT id,model,cost,ts FROM traces WHERE replay_of=? ORDER BY ts DESC", (t["id"],))
    if reps:
        out += ('<div class="card"><h3>Replays of this call</h3><table>' + "".join(
            f'<tr><td><a href="/trace/{r["id"]}">{r["id"]}</a></td><td>{e(r["model"])}</td><td>${r["cost"]:.3f}</td></tr>'
            for r in reps) + "</table></div>")
    return out


@app.post("/trace/{tid}/replay")
def replay_post(tid: str, csrf: str = Form(...), tier: str = Form("")):
    _csrf(csrf)
    try:
        new = run(tid, tier)
    except (ReplayError, gateway.GatewayError) as ex:
        return _error(str(ex))
    return RedirectResponse(f"/trace/{new}", 303)
