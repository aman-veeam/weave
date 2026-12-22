"""A human sets a change's model budget; Retry keeps it, or grants the risk class's budget again once it is used up."""
import json
import re

import pytest

from test_adversarial import client  # noqa: F401 - the shared logged-in console client
from test_graph import _change
from weave import config, db
from weave.cell import orchestrator
from weave.control import policy


def _escalated(cell, spent, budget):
    cid = _change(cell, "planning")
    db.run("UPDATE changes SET status='escalated', spent=?, budget=?, risk='high' WHERE id=?", (spent, budget, cid))
    return cid


def _events(cid):
    return [json.loads(r["data"]) for r in db.rows("SELECT data FROM audit WHERE change_id=? AND kind='change.budget_set'", (cid,))]


@pytest.mark.parametrize("amount, why", [("8.5", "more than what is already spent"), ("abc", "number of dollars"),
                                         ("nan", "at most"), ("100000", "at most"), ("-1", "more than")])
def test_bad_budgets_are_refused(cell, amount, why):
    cid = _escalated(cell, 8.92, 8.01)
    with pytest.raises(orchestrator.GateError, match=why):
        orchestrator.set_budget(cid, amount)
    assert orchestrator.get(cid)["budget"] == 8.01 and not _events(cid)


def test_a_closed_change_keeps_its_budget(cell):
    cid = _escalated(cell, 1.0, 2.0)
    db.run("UPDATE changes SET status='merged' WHERE id=?", (cid,))
    with pytest.raises(orchestrator.GateError, match="closed"):
        orchestrator.set_budget(cid, 5)


def test_retry_keeps_a_budget_the_human_set(cell, monkeypatch):
    monkeypatch.setattr(orchestrator, "start", lambda cid, recover=False: None)  # no agents: only the budget matters
    cid = _escalated(cell, 8.92, 8.01)
    orchestrator.set_budget(cid, "12.5", "plan needs a bit more")
    assert _events(cid) == [{"before": 8.01, "after": 12.5, "spent": 8.92, "comment": "plan needs a bit more"}]
    orchestrator.retry(cid)
    assert orchestrator.get(cid)["budget"] == 12.5  # not topped up to spent + the risk class's $8


def test_retry_tops_up_a_used_up_budget(cell, monkeypatch):
    monkeypatch.setattr(orchestrator, "start", lambda cid, recover=False: None)
    cid = _escalated(cell, 8.92, 8.01)
    orchestrator.retry(cid)
    assert orchestrator.get(cid)["budget"] == pytest.approx(8.92 + policy.risk_profile("high")["budget_usd"])


def test_console_sets_the_budget(client, cell):  # noqa: F811
    cid = _escalated(cell, 8.92, 8.01)
    page = client.get(f"/change/{cid}").text
    assert f'action="/change/{cid}/budget"' in page and "The budget is used up" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert client.post(f"/change/{cid}/budget", data={"csrf": csrf, "amount": "5"}).status_code == 400
    assert client.post(f"/change/{cid}/budget", data={"csrf": "bad", "amount": "15"}).status_code == 403
    assert client.post(f"/change/{cid}/budget", data={"csrf": csrf, "amount": "15"}).status_code == 303
    assert orchestrator.get(cid)["budget"] == 15.0
    assert "The budget is used up" not in client.get(f"/change/{cid}").text
    assert config.MAX_CHANGE_BUDGET >= 15


def test_budget_control_off_means_no_limit_and_on_brings_it_back(cell):
    from weave.control import gateway, router
    cid = _escalated(cell, 8.92, 8.01)
    with pytest.raises(gateway.BudgetExceeded):
        gateway._admit(cid, "default")
    orchestrator.set_budget_control(cid, False, "big refactor, cost does not matter")
    gateway._admit(cid, "default")  # no limit: the call is allowed
    assert router.escalate(cid, "planner", "default", "high", "test")  # a bigger model is always affordable
    orchestrator.set_budget_control(cid, False)  # already off: no second audit event
    ev = [json.loads(r["data"]) for r in db.rows("SELECT data FROM audit WHERE change_id=? AND kind='change.budget_control'", (cid,))]
    assert ev == [{"on": False, "budget": 8.01, "spent": 8.92, "comment": "big refactor, cost does not matter"}]
    orchestrator.set_budget_control(cid, True)
    with pytest.raises(gateway.BudgetExceeded):
        gateway._admit(cid, "default")
    db.run("UPDATE changes SET status='rejected' WHERE id=?", (cid,))
    with pytest.raises(orchestrator.GateError, match="closed"):
        orchestrator.set_budget_control(cid, False)


def test_console_stops_and_restores_budget_control(client, cell):  # noqa: F811
    cid = _escalated(cell, 8.92, 8.01)
    page = client.get(f"/change/{cid}").text
    assert f'action="/change/{cid}/budget-control/off"' in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert client.post(f"/change/{cid}/budget-control/maybe", data={"csrf": csrf}).status_code == 404
    assert client.post(f"/change/{cid}/budget-control/off", data={"csrf": csrf}).status_code == 303
    page = client.get(f"/change/{cid}").text
    assert "Budget control is OFF" in page and "no budget limit" in page and "no limit" in client.get("/").text
    assert client.post(f"/change/{cid}/budget-control/on", data={"csrf": csrf}).status_code == 303
    assert orchestrator.get(cid)["budget_off"] == 0
