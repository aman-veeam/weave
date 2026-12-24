"""Requirements only a person can check (live API, real account, by eye) never block the offline agents: they become a
checklist where the merge is decided."""
import json
import re

import pytest

from test_adversarial import client  # noqa: F401 - the shared logged-in console client
from test_graph import _change
from weave import db
from weave.cell import orchestrator, schema
from weave.graph import change_graph as cg


def _human_cis(cid, human=("R2",)):
    ch = orchestrator.get(cid)
    reqs = [dict(r, verify="human" if r["id"] in human else "agent", how="Run it on the test org" if r["id"] in human else "")
            for r in ch["cis"]["requirements"]]
    db.run("UPDATE changes SET cis=? WHERE id=?", (json.dumps(dict(ch["cis"], requirements=reqs)), cid))


def test_the_spec_analyst_can_mark_a_requirement_for_a_person():
    c = schema.cis({"requirements": [{"text": "a"}, {"text": "b", "verify": "human", "how": "GET /orgs on a test org"},
                                     {"text": "c", "verify": "robot", "how": "ignored"}]})
    assert [(r["verify"], r["how"]) for r in c["requirements"]] == [("agent", ""), ("human", "GET /orgs on a test org"), ("agent", "")]


def test_the_judge_does_not_block_on_a_human_check(cell, monkeypatch):
    cid = _change(cell, "reviewing")
    _human_cis(cid)
    ch = orchestrator.get(cid)
    matrix = [{"id": "R1", "gap": "", "code": ["a.py"], "tests": ["t.py:1"]}, {"id": "R2", "gap": "no test", "code": [], "tests": []}]
    monkeypatch.setattr(cg, "_load", lambda state: ch)
    monkeypatch.setattr(cg, "_review_context", lambda c: {"cell": {"id": "x"}, "matrix": matrix, "creep": []})
    logged, status = {}, []
    monkeypatch.setattr(cg.o, "log", lambda cid, agent, kind, data: logged.update({kind: data}))
    monkeypatch.setattr(cg.o, "set_status", lambda cid, s, note: status.append(s))
    state = {"review": {"verdict": "approve", "findings": []}, "security": {"findings": []},
             "validation": {"requirements": [{"id": "R1", "verdict": "met"}, {"id": "R2", "verdict": "not_met"}],
                            "constraint_violations": ["None observed"]}}
    assert cg.judge_node(state).goto == "gate_g3" and status == ["await_g3"]
    v = logged["validation"]
    assert v["blocking"] == [] and v["human_checks"] == [
        {"id": "R2", "text": ch["cis"]["requirements"][1]["text"], "how": "Run it on the test org", "agent_verdict": "not_met"}]


def test_the_pr_carries_the_human_checklist(cell):
    cid = _change(cell, "reviewing")
    _human_cis(cid)
    body = orchestrator._pr_body(orchestrator.get(cid), "Approved by me", {}, "abc")
    assert "### Verify by hand before merging" in body and "- [ ] R2: " in body and "How: Run it on the test org" in body
    assert "- [ ] R1" not in body


def test_g1_signature_stores_the_author_choice(cell, monkeypatch):
    monkeypatch.setattr(orchestrator, "start", lambda cid, recover=False: None)
    cid = _change(cell, "await_g1")
    orchestrator.approve_g1(cid, None, "", ["R1"])
    reqs = orchestrator.get(cid)["cis"]["requirements"]
    assert [r["verify"] for r in reqs] == ["human", "agent"]


def test_an_escalated_change_can_move_requirements_to_human_checks(cell):
    cid = _change(cell, "escalated")
    before = orchestrator.get(cid)["cis_hash"]
    with pytest.raises(orchestrator.GateError, match="why"):
        orchestrator.set_human_checks(cid, ["R2"], " ")
    orchestrator.set_human_checks(cid, ["R2", "R99"], "needs the live GitHub API")
    ch = orchestrator.get(cid)
    assert [r["verify"] for r in ch["cis"]["requirements"]] == ["agent", "human"] and ch["cis_hash"] != before
    gate = orchestrator.ledger(cid, "gate")[-1]["data"]
    assert gate["gate"] == "CIS" and gate["verdict"] == "amended" and gate["comment"] == "needs the live GitHub API"
    db.run("UPDATE changes SET status='building' WHERE id=?", (cid,))
    with pytest.raises(orchestrator.GateError, match="waits for you"):
        orchestrator.set_human_checks(cid, ["R1"], "x")


def test_escalation_panel_moves_requirements_to_human_checks(cell, client):  # noqa: F811
    cid = _change(cell, "escalated")
    db.run("UPDATE changes SET worktree=? WHERE id=?", (str(cell["repo"]), cid))
    page = client.get(f"/change/{cid}").text
    assert "Move to human checks" in page and 'style="' not in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert client.post(f"/change/{cid}/human-checks", data={"csrf": csrf, "ids": ["R2"], "comment": "live API"}).status_code == 303
    page = client.get(f"/change/{cid}").text
    assert "Checked by a person before merge (1)" in page
