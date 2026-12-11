"""Model router: cheapest tier first, escalation on failure, the caller's tier as a floor, budget as a brake."""
import json
import time
import uuid

import pytest

from weave import config, db
from weave.control import audit, gateway, router

SMALL, DEFAULT, HIGH = (config.MODEL_TIERS[t] for t in ("small", "default", "high"))
GOOD = json.dumps({"conflict": False})
MSG = [{"role": "user", "content": "x"}]


def _change(cell, budget=5.0, spent=0.0):
    cid = time.strftime("%y%m%d") + "-" + uuid.uuid4().hex[:6]
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,risk,ceiling,"
           "budget,spent) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
           (cid, "t", cell["id"], "building", 0, 0, "me", "s", "h", "m", "high", 3, budget, spent))
    return cid


def script(monkeypatch, *replies):
    """A backend that answers calls made with system "s" from `replies` in order (a string, or an exception to raise)
    and logs the models used."""
    models, queue = [], list(replies)

    def backend(model, system, messages):
        if system != "s":  # a background thread of an earlier, timed-out test must not eat this script
            raise gateway.GatewayError("stray call")
        models.append(model)
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r, 10, 5, 0.01
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, backend)
    return models


def escalations(cid):
    return [e["data"] for e in audit.events(cid) if e["kind"] == "router.escalate"]


# ---- the start tier -------------------------------------------------------------------------------------------

def test_start_tier_is_the_higher_of_policy_and_caller():
    assert router.plan("broadcast", "small") == ["small", "default", "high"]
    assert router.plan("spec_analyst", None) == ["small", "default", "high"]   # no caller preference: policy alone
    assert router.plan("development", None) == ["default", "high"]
    assert router.plan("development", "small") == ["default", "high"]         # policy start is a floor too
    assert router.plan("broadcast", "default") == ["default", "high"]         # the caller can raise the start
    assert router.plan("planner", "high") == ["high"]                         # critical-risk planning stays high
    assert router.plan("unlisted-agent", None) == ["default", "high"]


def test_broadcast_starts_on_the_small_model(cell, monkeypatch):
    models = script(monkeypatch, GOOD)
    cid = _change(cell)
    assert gateway.call_json(cid, "broadcast", "s", MSG, tier="small", required=("conflict",)) == {"conflict": False}
    assert models == [SMALL] and not escalations(cid)
    assert db.one("SELECT model FROM traces WHERE change_id=?", (cid,))["model"] == SMALL
    call = [e["data"] for e in audit.events(cid) if e["kind"] == "model.call"][0]
    assert call["tier"] == "small" and call["model"] == SMALL


def test_spec_analyst_without_a_tier_starts_small_and_a_developer_on_default(cell, monkeypatch):
    models = script(monkeypatch, GOOD, GOOD)
    cid = _change(cell)
    gateway.call_json(cid, "spec_analyst", "s", MSG)
    gateway.call_json(cid, "development", "s", MSG)
    assert models == [SMALL, DEFAULT]


def test_high_floor_is_kept(cell, monkeypatch):
    models = script(monkeypatch, GOOD)
    cid = _change(cell)
    gateway.call_json(cid, "planner", "s", MSG, tier="high")
    assert models == [HIGH]
    call = [e["data"] for e in audit.events(cid) if e["kind"] == "model.call"][0]
    assert call["tier"] == "high"


# ---- escalation -----------------------------------------------------------------------------------------------

def test_schema_failures_escalate_after_two_attempts(cell, monkeypatch):
    models = script(monkeypatch, "not json", "{}", GOOD)
    cid = _change(cell)
    assert gateway.call_json(cid, "broadcast", "s", MSG, tier="small", required=("conflict",)) == {"conflict": False}
    assert models == [SMALL, SMALL, DEFAULT]
    assert escalations(cid) == [{"agent": "broadcast", "from": "small", "to": "default", "reason": "schema"}]
    assert [r["model"] for r in db.rows("SELECT model FROM traces WHERE change_id=? ORDER BY ts", (cid,))] == models
    tiers = [e["data"]["tier"] for e in reversed(audit.events(cid)) if e["kind"] == "model.call"]  # events() is newest first
    assert tiers == ["small", "small", "default"]


def test_a_refusal_escalates_at_once(cell, monkeypatch):
    models = script(monkeypatch, gateway.GatewayError("the model declined this request"), GOOD)
    cid = _change(cell)
    gateway.call_json(cid, "broadcast", "s", MSG, tier="small")
    assert models == [SMALL, DEFAULT]
    assert escalations(cid)[0]["reason"] == "refusal"


def test_low_confidence_escalates(cell, monkeypatch):
    models = script(monkeypatch, json.dumps({"conflict": False, "confidence": 0.2}),
                    json.dumps({"conflict": False, "confidence": 0.9}))
    cid = _change(cell)
    assert gateway.call_json(cid, "broadcast", "s", MSG, tier="small")["confidence"] == 0.9
    assert models == [SMALL, DEFAULT] and escalations(cid)[0]["reason"] == "low_confidence"


def test_confidence_at_or_above_the_minimum_stays(cell, monkeypatch):
    models = script(monkeypatch, json.dumps({"confidence": 0.5}))
    gateway.call_json(_change(cell), "broadcast", "s", MSG, tier="small")
    assert models == [SMALL]


def test_other_gateway_errors_are_not_escalated(cell, monkeypatch):
    models = script(monkeypatch, gateway.GatewayError("cannot reach the model API"))
    cid = _change(cell)
    with pytest.raises(gateway.GatewayError, match="cannot reach"):
        gateway.call_json(cid, "broadcast", "s", MSG, tier="small")
    assert models == [SMALL] and not escalations(cid)


def test_the_top_tier_is_the_end_and_fails_as_before(cell, monkeypatch):
    models = script(monkeypatch, *["nope"] * 5)
    cid = _change(cell)
    with pytest.raises(gateway.GatewayError, match="did not return valid JSON after 3 attempts"):
        gateway.call_json(cid, "review", "s", MSG)
    assert models == [DEFAULT, DEFAULT, HIGH, HIGH, HIGH]
    assert [(e["from"], e["to"]) for e in escalations(cid)] == [("default", "high")]


def test_a_refusal_at_the_top_tier_is_raised(cell, monkeypatch):
    models = script(monkeypatch, gateway.GatewayError("the model declined this request"))
    with pytest.raises(gateway.GatewayError, match="declined"):
        gateway.call_json(_change(cell), "planner", "s", MSG, tier="high")
    assert models == [HIGH]


def test_low_confidence_at_the_top_tier_is_returned(cell, monkeypatch):
    models = script(monkeypatch, json.dumps({"confidence": 0.1}))
    assert gateway.call_json(_change(cell), "planner", "s", MSG, tier="high") == {"confidence": 0.1}
    assert models == [HIGH]


def test_the_escalated_tier_sees_the_schema_feedback(cell, monkeypatch):
    seen = []

    def backend(model, system, messages):
        if system != "s":
            raise gateway.GatewayError("stray call")
        seen.append((model, len(messages)))
        return ("bad" if len(seen) < 3 else GOOD), 1, 1, 0.0
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, backend)
    gateway.call_json(_change(cell), "broadcast", "s", MSG, tier="small", required=("conflict",))
    assert seen == [(SMALL, 1), (SMALL, 3), (DEFAULT, 5)]


# ---- budget ---------------------------------------------------------------------------------------------------

def test_a_nearly_spent_budget_stops_escalation(cell, monkeypatch):
    models = script(monkeypatch, *["nope"] * 3)
    cid = _change(cell, budget=1.0, spent=0.9)  # $0.10 left, below min_budget_to_escalate_usd
    with pytest.raises(gateway.GatewayError, match="did not return valid JSON"):
        gateway.call_json(cid, "broadcast", "s", MSG, tier="small")
    assert models == [SMALL] * 3 and not escalations(cid)


def test_a_refusal_with_no_budget_to_escalate_is_raised(cell, monkeypatch):
    models = script(monkeypatch, gateway.GatewayError("the model declined this request"))
    cid = _change(cell, budget=1.0, spent=0.9)
    with pytest.raises(gateway.GatewayError, match="declined"):
        gateway.call_json(cid, "broadcast", "s", MSG, tier="small")
    assert models == [SMALL] and not escalations(cid)


def test_low_confidence_with_no_budget_is_returned(cell, monkeypatch):
    models = script(monkeypatch, json.dumps({"confidence": 0.1}))
    cid = _change(cell, budget=1.0, spent=0.9)
    assert gateway.call_json(cid, "broadcast", "s", MSG, tier="small") == {"confidence": 0.1}
    assert models == [SMALL]


def test_an_unlimited_budget_can_always_escalate(cell, monkeypatch):
    models = script(monkeypatch, "nope", "nope", GOOD)
    cid = _change(cell, budget=0.0)
    gateway.call_json(cid, "broadcast", "s", MSG, tier="small")
    assert models == [SMALL, SMALL, DEFAULT]


# ---- call_tools (Deep Agents runtime) -------------------------------------------------------------------------

BLOCKS = [{"type": "text", "text": "done"}]


def tool_script(monkeypatch, *replies):
    """A tool backend answering calls made with system "s" from `replies` in order (blocks, or an exception)."""
    models, queue = [], list(replies)

    def backend(model, system, messages, tools, tool_choice):
        if system != "s":
            raise gateway.GatewayError("stray call")
        models.append(model)
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r, 10, 5, 0.01
    monkeypatch.setitem(gateway.TOOL_BACKENDS, config.BACKEND, backend)
    return models


def protocol_error():
    return gateway.ToolProtocolError("no valid tool calls after 3 attempts", "garbage", 30, 15, 0.03)


def test_call_tools_starts_at_the_policy_tier_and_keeps_the_high_floor(cell, monkeypatch):
    models = tool_script(monkeypatch, BLOCKS, BLOCKS)
    cid = _change(cell)
    assert gateway.call_tools(cid, "broadcast", "s", MSG, [], tier=None) == BLOCKS
    gateway.call_tools(cid, "planner", "s", MSG, [], tier="high")
    assert models == [SMALL, HIGH]


def test_call_tools_escalates_on_a_tool_protocol_failure_and_bills_the_failed_tier(cell, monkeypatch):
    models = tool_script(monkeypatch, protocol_error(), BLOCKS)
    cid = _change(cell)
    assert gateway.call_tools(cid, "development", "s", MSG, [], run_id="r-proto") == BLOCKS
    assert models == [DEFAULT, HIGH]
    assert escalations(cid)[0] == {"agent": "development", "from": "default", "to": "high",
                                                       "reason": "tool_protocol", "run": "r-proto"}
    traces = db.rows("SELECT model, cost FROM traces WHERE change_id=? ORDER BY ts", (cid,))
    assert [t["model"] for t in traces] == [DEFAULT, HIGH] and traces[0]["cost"] == pytest.approx(0.03)


def test_call_tools_escalates_on_refusal_and_the_run_stays_on_the_higher_tier(cell, monkeypatch):
    models = tool_script(monkeypatch, gateway.GatewayError("the model declined this request"), BLOCKS, BLOCKS)
    cid = _change(cell)
    gateway.call_tools(cid, "development", "s", MSG, [], run_id="r-sticky")
    gateway.call_tools(cid, "development", "s", MSG, [], run_id="r-sticky")  # next step of the same run
    assert models == [DEFAULT, HIGH, HIGH]
    assert [e["reason"] for e in escalations(cid)] == ["refusal"]


def test_call_tools_does_not_escalate_other_errors_or_past_the_top(cell, monkeypatch):
    tool_script(monkeypatch, gateway.GatewayError("rate limited by the model provider"))
    cid = _change(cell)
    with pytest.raises(gateway.GatewayError, match="rate limited"):
        gateway.call_tools(cid, "development", "s", MSG, [])
    tool_script(monkeypatch, protocol_error())
    with pytest.raises(gateway.ToolProtocolError):
        gateway.call_tools(cid, "planner", "s", MSG, [], tier="high")
    assert not escalations(cid)


def test_call_tools_holds_position_when_the_budget_is_low(cell, monkeypatch):
    tool_script(monkeypatch, protocol_error())
    cid = _change(cell, budget=1.0, spent=0.9)
    with pytest.raises(gateway.ToolProtocolError):
        gateway.call_tools(cid, "development", "s", MSG, [])
    assert not escalations(cid)
