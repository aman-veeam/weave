"""Model router: start on the cheapest tier the policy allows for an agent, climb only when that tier fails.

The rules live in policy.toml `[router]`, so a reviewed PR changes them, not code. The ladder is small, default,
high. A call starts at the higher of the agent's policy start tier and the tier its caller asked for: the caller's
tier is a floor, never a ceiling, so critical-risk planning that asks for "high" always gets "high". A caller that
passes no tier (None) has no preference, and the policy start tier applies alone.

call_json escalates one rung when a tier burns `escalate_after` failed schema attempts, when the backend refuses,
or when the reply reports a `confidence` below `min_confidence`. call_tools (the Deep Agents runtime) escalates
when the backend refuses or never produces valid tool calls. Both stop at the top tier and fail as they always
did, and both hold position when the change has less than `min_budget_to_escalate_usd` left, because the next
rung costs more than the last one.

An escalation sticks to the agent run: once a run's step needed a higher tier, its later steps start there, so a
tool loop does not pay for the same failure on every step. This lives in memory only; after a restart a resumed
run starts at its policy tier again.
"""
import threading

from .. import db
from . import audit, policy

_run_tier: dict[str, str] = {}  # run id -> the tier this run escalated to
_lock = threading.Lock()

REFUSAL = "declined"  # the backends' refusal message: "the model declined this request"


def _cfg() -> dict:
    return policy.rules()["router"]


def plan(agent: str, tier: str | None, run_id: str = "") -> list[str]:
    """The tiers to try, in order. Raises ValueError for a tier that is not on the ladder."""
    ladder = _cfg()["ladder"]
    with _lock:
        sticky = _run_tier.get(run_id) if run_id else None
    wanted = [t for t in (_cfg()["start"].get(agent), tier, sticky) if t] or ["default"]
    return ladder[max(ladder.index(t) for t in wanted):]


def escalate_after() -> int:
    return _cfg()["escalate_after"]


def is_refusal(e: Exception) -> bool:
    return REFUSAL in str(e)


def low_confidence(obj: dict) -> bool:
    c = obj.get("confidence")
    return isinstance(c, (int, float)) and not isinstance(c, bool) and c < _cfg()["min_confidence"]


def escalate(change_id: str, agent: str, frm: str, to: str, reason: str, run_id: str = "") -> bool:
    """Record the move to the next tier and return True, unless the change cannot afford it. With a run id, the
    run's later calls start at the new tier."""
    ch = db.one("SELECT spent, budget, budget_off FROM changes WHERE id=?", (change_id,))
    if ch and ch["budget"] and not ch["budget_off"] and ch["budget"] - ch["spent"] < _cfg()["min_budget_to_escalate_usd"]:
        return False
    audit.record("router", "router.escalate", change_id, agent=agent, **{"from": frm}, to=to, reason=reason,
                 **({"run": run_id} if run_id else {}))
    if run_id:
        with _lock:
            _run_tier[run_id] = to
    return True
