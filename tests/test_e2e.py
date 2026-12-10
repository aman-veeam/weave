"""Full change through every gate with a scripted model: no network, no cost, deterministic."""
import json
import time

from weave import config, db
from weave.cell import orchestrator, workspace
from weave.control import audit, bus, gateway

SPEC = (config.ROOT / "demo" / "specs" / "oidc-discovery-endpoints.md").read_bytes()
TARGET = "app/oidc.py"  # in RW-AMER-PROD-TEST/auth-service

CIS = {"title": "OIDC discovery endpoints", "workload": "Authentication", "platform": "Python service",
       "feature": "Advertise token endpoint and scopes", "change_type": "feature",
       "requirements": [{"id": "R1", "text": "Discovery document includes token_endpoint = issuer + /oauth2/token", "must": True, "source": ["S5"]},
                        {"id": "R2", "text": "Discovery document lists scopes_supported openid, profile, email", "must": True, "source": ["S6"]}],
       "acceptance": [{"requirement": "R1", "given": "the default issuer", "when": "discovery_document()", "then": "token_endpoint set", "source": ["S5"]},
                      {"requirement": "R2", "given": "the default issuer", "when": "discovery_document()", "then": "three scopes", "source": ["S6"]}],
       "constraints": [{"text": "discovery_document keeps its name and takes no arguments", "source": ["S9"]}], "out_of_scope": [],
       "entities": ["discovery_document"], "questions": [], "warnings": []}

OLD_RETURN = '    return {"issuer": ISSUER, "jwks_uri": f"{ISSUER}/.well-known/jwks.json"}\n'
NEW_RETURN = '''    """OpenID Provider metadata for the discovery endpoint."""
    return {
        "issuer": ISSUER,
        "jwks_uri": f"{ISSUER}/.well-known/jwks.json",
        "token_endpoint": f"{ISSUER}/oauth2/token",
        "scopes_supported": ["openid", "profile", "email"],
    }
'''

TESTS = '''from app.oidc import ISSUER, discovery_document


def test_r1_token_endpoint():
    """R1: the token endpoint is advertised under the issuer."""
    assert discovery_document()["token_endpoint"] == f"{ISSUER}/oauth2/token"


def test_r2_scopes_supported():
    """R2: exactly these scopes, in this order; existing fields unchanged."""
    doc = discovery_document()
    assert doc["scopes_supported"] == ["openid", "profile", "email"]
    assert doc["jwks_uri"] == f"{ISSUER}/.well-known/jwks.json"
'''


def act(*actions):
    return json.dumps({"thought": "scripted", "actions": [{"tool": t, "args": a} for t, a in actions]})


class FakeModel:
    def __init__(self):
        self.reviews = 0
        self.calls = []

    def __call__(self, model, system, messages):
        self.calls.append(system[:80])
        turn = sum(1 for m in messages if m["role"] == "assistant")
        if "quarantined extractor" in system:
            return json.dumps(CIS), 1000, 500, 0.01
        if "Role: Planner" in system:
            return act(("finish", {"tasks": [
                {"id": "T1", "agent": "development", "title": "Extend discovery document", "requirements": ["R1", "R2"],
                 "files": [TARGET], "depends_on": []},
                {"id": "T2", "agent": "test", "title": "Acceptance tests", "requirements": ["R1", "R2"],
                 "files": ["tests/test_discovery.py"], "depends_on": []}],
                "contracts": [{"name": "discovery_document", "signature": "discovery_document() -> dict",
                               "semantics": "adds token_endpoint and scopes_supported; issuer and jwks_uri unchanged"}],
                "design_notes": "Build on ISSUER", "risks": []})), 800, 300, 0.01
        if "Role: Development agent" in system:
            if turn == 0:
                return act(("read_file", {"path": TARGET}),
                           ("write_file", {"path": "tests/sneaky.py", "content": "x = 1\n"}),  # must be denied
                           ("replace_in_file", {"path": TARGET, "old": OLD_RETURN, "new": NEW_RETURN})), 900, 400, 0.01
            if "ROUND 2" in messages[0]["content"] and turn == 1:
                return act(("replace_in_file", {"path": TARGET,
                                                "old": '    """OpenID Provider metadata for',
                                                "new": '    """OpenID Provider metadata (OpenID Connect Discovery 1.0) for'})), 900, 100, 0.01
            return act(("finish", {"summary": "extended discovery_document",
                                   "requirements": {"R1": f"{TARGET} token_endpoint", "R2": f"{TARGET} scopes_supported"},
                                   "files": [TARGET]})), 500, 200, 0.01
        if "Role: Test agent" in system:
            if turn == 0:
                return act(("write_file", {"path": "tests/test_discovery.py", "content": TESTS})), 700, 300, 0.01
            return act(("finish", {"summary": "2 tests", "tests": [{"name": "test_r1_token_endpoint", "requirement": "R1"}]})), 300, 100, 0.01
        if "Role: Code Review agent" in system:
            self.reviews += 1
            if self.reviews == 1:  # first round: force one loop back to Development
                return act(("finish", {"verdict": "request_changes", "summary": "docstring", "findings": [
                    {"id": "F1", "severity": "major", "file": TARGET, "line": 5,
                     "comment": "name the spec it follows", "suggestion": "mention OpenID Connect Discovery 1.0"}]})), 900, 200, 0.01
            return act(("finish", {"verdict": "approve", "summary": "fine", "findings": []})), 900, 100, 0.01
        if "Role: Requirements Validator" in system:
            return act(("finish", {"summary": "all met", "requirements": [
                {"id": "R1", "verdict": "met", "evidence": ["tests/test_discovery.py:4"]},
                {"id": "R2", "verdict": "met", "evidence": ["tests/test_discovery.py:9"]}]})), 900, 200, 0.01
        raise AssertionError("unexpected prompt: " + system[:200])


def wait(cid, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        ch = orchestrator.get(cid)
        if ch["status"] not in orchestrator.RUNNING and not orchestrator.is_active(cid):
            return ch
        time.sleep(0.2)
    raise AssertionError(f"stuck in {orchestrator.get(cid)['status']}")


def test_full_change_through_all_gates(cell, monkeypatch):
    fake = FakeModel()
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, fake)

    cid = orchestrator.submit("oidc-discovery-endpoints.md", SPEC)
    ch = wait(cid)
    assert ch["status"] == "await_g1", ch["note"]
    assert ch["cell"] == "auth-service"  # routed from the CIS workload, not chosen by hand
    assert ch["risk"] == "medium"  # a feature; nothing calls discovery_document, so app/main.py is not in the radius
    assert ch["ceiling"] == 3 and ch["cis"]["impact"]["files"] == [TARGET]

    orchestrator.approve_g1(cid)
    ch = wait(cid)
    assert ch["status"] == "await_g2", ch["note"]
    assert len(ch["cis_hash"]) == 64

    orchestrator.approve_g2(cid)
    ch = wait(cid)
    assert ch["status"] == "await_g3", ch["note"]
    assert ch["round"] == 1 and fake.reviews == 2  # one review loop happened

    denied = [e for e in audit.events(cid) if e["kind"] == "policy.deny"]
    assert any(e["data"]["rule"] == "scope.write" and e["data"]["args"]["path"] == "tests/sneaky.py" for e in denied)
    checks = orchestrator.latest(cid, "checks", 1)
    assert checks["passed"] and "tests/sneaky.py" not in checks["files"]
    assert [d["status"] for d in db.rows("SELECT status FROM decisions WHERE change_id=?", (cid,))] == ["committed"]

    orchestrator.approve_g3(cid, "looks good")
    ch = orchestrator.get(cid)
    assert ch["status"] == "merged", ch["note"]
    log = workspace.git(cell["repo"], "log", "-1", "--format=%B")
    assert f"WEAVE-Change: {cid}" in log and "Approved-by:" in log
    r = workspace.run_command(cell["repo"], cell["test_command"], env=cell.get("env"))
    assert r["code"] == 0, r["output"]
    assert ch["spent"] > 0 and audit.verify()[0]

    runs = db.rows("SELECT agent, status, model, tokens FROM runs WHERE change_id=?", (cid,))
    assert {r["agent"] for r in runs} == {"planner", "development", "test", "review", "validator"}
    assert all(r["status"] == "finished" and r["model"] and r["tokens"] > 0 for r in runs)
    topics = {e["topic"] for e in bus.read(0, change_id=cid, limit=1000)}
    assert {"agent.spawn", "tool.call", "policy.deny", "model.call", "decision.committed", "gate.G3"} <= topics
    kg = bus.read(0, topic_prefix="kg.node.changed", limit=1000)
    assert any(e["payload"]["cell"] == f"auth-service@{cid}" and TARGET in e["payload"]["files"] for e in kg)
    main = [e["payload"] for e in kg if e["payload"]["cell"] == "auth-service"]
    assert any(f"py:{TARGET}::discovery_document" in p["modified"] for p in main)
    assert any("py:tests/test_discovery.py::test_r1_token_endpoint" in p["added"] for p in main)
    oidc = (cell["repo"] / TARGET).read_bytes()
    assert oidc.startswith(b"\xef\xbb\xbf") and b"\r\n" not in oidc  # agent edits keep the file's BOM and LF endings


def test_kill_switch_stops_a_running_change(cell, monkeypatch):
    def slow(model, system, messages):
        time.sleep(0.5)
        return json.dumps(CIS), 10, 10, 0.0
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, slow)
    cid = orchestrator.submit("spec.txt", b"Add a token endpoint to the OIDC discovery document.")
    orchestrator.kill(cid)
    ch = wait(cid)
    assert ch["status"] == "killed"


def test_broadcast_delivers_kg_changes_to_subscribed_runs(cell):
    from weave.cell import broadcast
    db.run("INSERT INTO runs(id,change_id,cell,agent,task,tier,level,status,started,subscriptions) "
           "VALUES('r-sub','c-x','auth-service','test','t','default',2,'running',0,'[\"src/a.py\"]')")
    db.run("INSERT INTO runs(id,change_id,cell,agent,task,tier,level,status,started,subscriptions) "
           "VALUES('r-other','c-x','auth-service','review','t','default',1,'running',0,'[\"src/b.py\"]')")
    bus.publish("kg.node.changed", "c-x", "test", cell="auth-service@c-x", files=["src/a.py"], added=["py:src/a.py::f"],
                modified=[], removed=[], sha="worktree:abc", source_run="r-writer")
    notes = broadcast.drain("r-sub")
    assert len(notes) == 1 and "src/a.py" in notes[0] and broadcast.drain("r-other") == []
    broadcast.ack("r-sub", "c-x")
    assert db.one("SELECT acked FROM inbox WHERE run_id='r-sub'")["acked"]


def test_decision_conflicts_go_through_the_small_model_judge(cell, monkeypatch):
    from weave.cell import decisions
    verdict = {"conflict": False}
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: (json.dumps(verdict), 10, 5, 0.0))
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md) "
           "VALUES('c-j','t','auth-service','building',0,0,'me','s','h','m')")
    assert decisions.propose("c-j", "implementation", ["retry"], "development", "use async retry")[0]
    assert decisions.propose("c-j", "implementation", ["retry"], "test", "retry is idempotent")[0]  # judged compatible
    verdict["conflict"] = True
    ok, msg = decisions.propose("c-j", "implementation", ["retry"], "review", "use a lock instead")
    assert not ok and "REJECTED" in msg
    assert db.one("SELECT model FROM traces WHERE change_id='c-j' AND agent='broadcast'")["model"] == config.MODEL_TIERS["small"]
