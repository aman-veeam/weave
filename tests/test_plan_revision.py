"""G2 send-back: the planner revises the plan it is shown instead of starting over, and every piece of feedback the
engineer gave stays in front of it."""
import json

import pytest

from test_adversarial import client  # noqa: F401  (the shared logged-in console client)
from test_e2e import FakeModel, act, wait
from weave import config, web
from weave.cell import orchestrator
from weave.control import audit, gateway

PLAN_V1 = {"tasks": [
    {"id": "T1", "agent": "development", "title": "Add restore_one", "requirements": ["R1", "R2"],
     "files": ["src/restore/k8s/pvc.py"], "depends_on": []},
    {"id": "T2", "agent": "test", "title": "Acceptance tests", "requirements": ["R1", "R2"],
     "files": ["tests/test_single_restore.py"], "depends_on": []}],
    "contracts": [{"name": "PvcRestorer.restore_one", "signature": "restore_one(snapshot_id, pvc_name) -> str",
                   "semantics": "returns restored|unchanged"}],
    "design_notes": "Reuse catalog.find", "risks": []}


class PlannerSpy(FakeModel):
    """The e2e model, with a planner that records its task text and renames the contract on each revision."""

    def __init__(self):
        super().__init__()
        self.plan_tasks = []

    def __call__(self, model, system, messages):
        if "Role: Planner" in system:
            if sum(1 for m in messages if m["role"] == "assistant") == 0:
                self.plan_tasks.append(messages[0]["content"])
            plan = json.loads(json.dumps(PLAN_V1))
            plan["contracts"][0]["name"] += f" v{len(self.plan_tasks)}"
            return act(("finish", plan)), 800, 300, 0.01
        return super().__call__(model, system, messages)


@pytest.fixture
def at_g2(cell, monkeypatch):
    spy = PlannerSpy()
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, spy)
    cid = orchestrator.submit("pvc-single-restore.md", b"Restore one PVC by name.")
    assert wait(cid)["status"] == "await_g1"
    orchestrator.approve_g1(cid)
    assert wait(cid)["status"] == "await_g2"
    yield cid, spy
    orchestrator.reject(cid, "test cleanup")


def test_first_plan_is_drafted_from_the_spec_alone(at_g2):
    _, spy = at_g2
    assert len(spy.plan_tasks) == 1
    assert "REVISE THIS PLAN" not in spy.plan_tasks[0] and "ENGINEER FEEDBACK" not in spy.plan_tasks[0]


def test_send_back_revises_the_previous_plan_and_keeps_all_feedback(at_g2):
    cid, spy = at_g2
    orchestrator.reject_g2(cid, "Keep restore_all untouched")
    ch = wait(cid)
    assert ch["status"] == "await_g2"
    second = spy.plan_tasks[1]
    assert "REVISE THIS PLAN" in second and "PvcRestorer.restore_one v1" in second  # it sees the plan it corrects
    assert '<untrusted_data source="previous plan">' in second  # agent-written text is data, not instructions
    assert "1. Keep restore_all untouched" in second
    assert ch["plan"]["feedback_history"] == ["Keep restore_all untouched"]
    assert ch["plan"]["contracts"][0]["name"] == "PvcRestorer.restore_one v2"

    orchestrator.reject_g2(cid, "Name the error RestoreError")
    ch = wait(cid)
    third = spy.plan_tasks[2]
    assert "PvcRestorer.restore_one v2" in third and "PvcRestorer.restore_one v1" not in third  # the latest plan
    assert "1. Keep restore_all untouched" in third and "2. Name the error RestoreError" in third  # nothing lost
    assert ch["plan"]["feedback_history"] == ["Keep restore_all untouched", "Name the error RestoreError"]


def test_send_back_needs_a_reason(at_g2):
    cid, _ = at_g2
    with pytest.raises(orchestrator.GateError, match="what to change"):
        orchestrator.reject_g2(cid, "  ")
    assert orchestrator.get(cid)["status"] == "await_g2"


# ---- the engineer edits the plan at G2 ---------------------------------------------------------------------------

def edited(**changes):
    plan = json.loads(json.dumps(PLAN_V1))
    plan["contracts"][0]["name"] = "PvcRestorer.restore_one"
    plan.update(changes)
    return plan


def test_an_edit_is_saved_checked_and_still_waits_for_approval(at_g2):
    cid, spy = at_g2
    plan = edited()
    plan["tasks"][0]["requirements"] = ["R1"]  # R2 now only in the test task
    plan["tasks"].append({"id": "T3", "agent": "development", "title": "Touch the API", "requirements": ["R2"],
                          "files": ["src/restore/api.py", "tests/oops.py"], "depends_on": ["T1"]})
    plan["contracts"][0]["signature"] = "restore_one(snapshot_id: str, pvc_name: str) -> str"
    orchestrator.edit_plan(cid, plan)
    ch = orchestrator.get(cid)
    assert ch["status"] == "await_g2" and len(spy.plan_tasks) == 1  # no model call; the human still approves
    assert ch["plan"]["edited_by"] == orchestrator.human()
    assert [t["id"] for t in ch["plan"]["tasks"]] == ["T1", "T2", "T3"]
    assert ch["plan"]["contracts"][0]["signature"] == "restore_one(snapshot_id: str, pvc_name: str) -> str"
    assert ch["plan"]["out_of_scope_files"] == ["tests/oops.py"]  # the same checks as a Planner plan
    ev = [e for e in audit.events(cid) if e["kind"] == "plan.edited"][0]["data"]
    assert ev["tasks_before"] == 2 and ev["tasks_after"] == 3 and set(ev["changed"]) == {"tasks", "contracts"}


def test_a_send_back_after_an_edit_revises_the_edited_plan(at_g2):
    cid, spy = at_g2
    orchestrator.edit_plan(cid, edited(design_notes="Use the catalog index, not a scan"))
    orchestrator.reject_g2(cid, "Add a dry-run flag")
    wait(cid)
    assert "Use the catalog index, not a scan" in spy.plan_tasks[1]


@pytest.mark.parametrize("change,error", [
    ({"tasks": []}, "at least one task"),
    ({"tasks": [{**PLAN_V1["tasks"][0], "requirements": ["R9"]}]}, "unknown requirement R9"),
    ({"tasks": [{**PLAN_V1["tasks"][0], "files": ["../outside.py"]}]}, "not a repository file path"),
    ({"tasks": [{**PLAN_V1["tasks"][0], "depends_on": ["T1"]}]}, "depends on T1"),
    ({"tasks": [PLAN_V1["tasks"][0], PLAN_V1["tasks"][0]]}, "unique"),
    ({"tasks": [{**PLAN_V1["tasks"][0], "title": ""}]}, "needs a title"),
])
def test_a_bad_edit_is_refused_and_changes_nothing(at_g2, change, error):
    cid, _ = at_g2
    before = orchestrator.get(cid)["plan"]
    with pytest.raises(orchestrator.GateError, match=error):
        orchestrator.edit_plan(cid, edited(**change))
    assert orchestrator.get(cid)["plan"] == before


def test_the_console_form_round_trips_and_escapes(at_g2, client):
    cid, _ = at_g2
    page = client.get(f"/change/{cid}").text
    assert 'action="/change/' + cid + '/g2/edit"' in page and 'name="t0_title"' in page and 'name="c1_name"' in page
    form = {"csrf": web._mac("csrf"), "n_tasks": "3", "n_contracts": "2",
            "t0_id": "T1", "t0_title": "<script>x</script>", "t0_agent": "development",
            "t0_files": "src/restore/k8s/pvc.py\n", "t0_reqs": "R1, R2", "t0_after": "",
            "t1_id": "T2", "t1_title": "Acceptance tests", "t1_agent": "test", "t1_delete": "1",
            "t2_id": "", "t2_title": "New tests", "t2_agent": "test", "t2_files": "tests/test_new.py", "t2_reqs": "R1, R2",
            "c0_name": "PvcRestorer.restore_one", "c0_signature": "restore_one(a, b) -> str", "c0_semantics": "s",
            "c1_name": "", "c1_signature": "", "design_notes": "n", "risks": "r1\nr2"}
    assert client.post(f"/change/{cid}/g2/edit", data=form).status_code == 303
    plan = orchestrator.get(cid)["plan"]
    assert [(t["id"], t["title"]) for t in plan["tasks"]] == [("T1", "<script>x</script>"), ("T2", "New tests")]
    assert plan["risks"] == ["r1", "r2"] and len(plan["contracts"]) == 1
    page = client.get(f"/change/{cid}").text
    assert "<script>x</script>" not in page and "&lt;script&gt;x&lt;/script&gt;" in page
    assert client.post(f"/change/{cid}/g2/edit", data={**form, "csrf": "x" * 64}).status_code == 403
