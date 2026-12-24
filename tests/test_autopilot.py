"""The build loop runs without a human: Development then Test, rounds that extend while they improve, and requirements
no offline agent can verify moved to the PR's checklist instead of blocking."""
from pathlib import Path

import pytest

from test_graph import _change
from weave import config, db
from weave.cell import orchestrator, workspace
from weave.control import policy
from weave.graph import change_graph as cg


@pytest.mark.policy_lanes
def test_one_approval_before_the_build_for_every_risk_but_critical():
    assert all(policy.risk_profile(r).get("fast_lane") for r in ("low", "medium", "high"))
    assert not policy.risk_profile("critical").get("fast_lane")


def test_test_runs_after_development():
    edges = {(e.source, e.target) for e in cg.graph().get_graph().edges}
    assert {("prepare_round", "dev"), ("dev", "test"), ("test", "commit")} <= edges
    assert ("prepare_round", "test") not in edges


def _at_limit(cell, rnd, prev_blockers, prev_stage=1, base=None):
    cid = _change(cell, "reviewing")
    plan = {"round_limit": rnd + 1, **({"round_base": base} if base else {})}
    orchestrator.update(cid, round=rnd, plan=plan)
    orchestrator.log(cid, "orchestrator", "outcome", {"round": rnd - 1, "stage": prev_stage, "blockers": prev_blockers})
    return cid


def test_the_loop_goes_on_past_the_limit_while_it_improves(cell):
    cid = _at_limit(cell, 2, prev_blockers=5)
    cmd = cg.next_round({"cid": cid, "why": "2 review finding(s)", "stage": 1, "blockers": 2})
    ch = orchestrator.get(cid)
    assert cmd.goto == "prepare_round" and ch["status"] == "building" and ch["round"] == 3
    assert ch["plan"]["round_limit"] == 4 and ch["plan"]["round_base"] == 3
    assert db.one("SELECT 1 FROM audit WHERE kind='round.extended' AND change_id=?", (cid,))


def test_getting_past_the_checks_counts_as_progress(cell):
    cid = _at_limit(cell, 2, prev_blockers=1, prev_stage=0)
    assert cg.next_round({"cid": cid, "why": "x", "stage": 1, "blockers": 4}).goto == "prepare_round"


def test_a_stuck_loop_escalates(cell):
    cid = _at_limit(cell, 2, prev_blockers=2)
    cmd = cg.next_round({"cid": cid, "why": "2 review finding(s)", "stage": 1, "blockers": 2})
    ch = orchestrator.get(cid)
    assert cmd.goto == "escalate" and ch["status"] == "escalated" and "no better" in ch["note"]


def test_the_automatic_extension_has_a_hard_cap(cell):
    rnd = 3 + config.AUTO_EXTRA_ROUNDS - 1
    cid = _at_limit(cell, rnd, prev_blockers=9, base=3)
    cmd = cg.next_round({"cid": cid, "why": "x", "stage": 1, "blockers": 1})
    assert cmd.goto == "escalate" and "automatic limit" in orchestrator.get(cid)["note"]


def test_retry_starts_a_fresh_set_of_rounds(cell, monkeypatch, tmp_path):
    cid = _at_limit(cell, 5, prev_blockers=1, base=3)
    orchestrator.update(cid, status="escalated", worktree=str(tmp_path / "wt"))
    monkeypatch.setattr(orchestrator, "start", lambda *a, **k: None)
    orchestrator.retry(cid)
    ch = orchestrator.get(cid)
    assert "round_base" not in ch["plan"] and ch["plan"]["round_limit"] == 6 + config.MAX_REVIEW_ROUNDS


def test_unverifiable_twice_moves_to_the_human_checklist(cell):
    cid = _change(cell, "reviewing")
    orchestrator.update(cid, round=1)
    rid = orchestrator.get(cid)["cis"]["requirements"][0]["id"]
    orchestrator.log(cid, "validator", "validation", {"round": 0, "requirements": [{"id": rid, "verdict": "unverifiable"}]})
    val = {"requirements": [{"id": rid, "verdict": "unverifiable", "note": "needs the live GitHub API"}]}
    ch = cg._defer_unverifiable(orchestrator.get(cid), val)
    r = next(x for x in ch["cis"]["requirements"] if x["id"] == rid)
    assert r["verify"] == "human" and "live GitHub API" in r["how"]
    gate = orchestrator.ledger(cid, "gate")[-1]["data"]
    assert gate["gate"] == "CIS" and gate["verdict"] == "deferred" and gate["by"] == "orchestrator"


def test_unverifiable_once_still_blocks(cell):
    cid = _change(cell, "reviewing")
    orchestrator.update(cid, round=1)
    rid = orchestrator.get(cid)["cis"]["requirements"][0]["id"]
    orchestrator.log(cid, "validator", "validation", {"round": 0, "requirements": [{"id": rid, "verdict": "not_met"}]})
    ch = cg._defer_unverifiable(orchestrator.get(cid), {"requirements": [{"id": rid, "verdict": "unverifiable"}]})
    assert all(r.get("verify") != "human" for r in ch["cis"]["requirements"])


def test_commit_refuses_a_folder_inside_another_checkout(cell, tmp_path):
    inner = Path(cell["repo"]) / "x"
    inner.mkdir(exist_ok=True)
    (inner / "junk.py").write_text("x = 1\n")
    head = workspace.head_sha(Path(cell["repo"]))
    try:
        with pytest.raises(workspace.WorkspaceError, match="not the top of its own git worktree"):
            workspace.commit(inner, "would sweep the whole checkout")
        assert workspace.head_sha(Path(cell["repo"])) == head
    finally:
        (inner / "junk.py").unlink()
        inner.rmdir()
