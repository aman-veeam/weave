"""Attacks on WEAVE itself: console auth, policy bypasses, hostile model output, budget, pause, races."""
import json
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_e2e import CIS, wait
from weave import config, db, web
from weave.cell import orchestrator, workspace
from weave.control import audit, gateway, policy


# ---- console --------------------------------------------------------------------------------------------------

_session = {}


@pytest.fixture
def client(cell):
    """Logged-in client. The login link is single-use, so one login is shared by every console test."""
    web.ALLOWED_HOSTS.add("testserver")
    if "c" not in _session:
        c = TestClient(web.app, follow_redirects=False)
        assert c.get("/").status_code == 403  # no session yet
        assert c.get("/?token=wrong").status_code == 403
        for _ in range(3):  # opening the link (or a browser preloading it) only shows the Sign in button
            page = c.get(f"/?token={web.ENTRY}")
            assert page.status_code == 200 and 'action="/login"' in page.text and "set-cookie" not in page.headers
        assert c.get("/").status_code == 403  # still no session
        assert c.post("/login", data={"token": "wrong"}).status_code == 403
        assert c.post("/login", data={"token": web.ENTRY}, headers={"sec-fetch-site": "cross-site"}).status_code == 403
        r = c.post("/login", data={"token": web.ENTRY})
        assert r.status_code == 303
        _session.update(c=c, cookie=r.headers["set-cookie"].lower())
    return _session["c"]


def login(c):
    return c


def test_console_rejects_unknown_host_and_reused_login_link(client):
    assert client.get("/", headers={"host": "evil.example:8765"}).status_code == 400
    for bad in ("localhost.evil.example", "127.0.0.1.nip.io:8765", "localhost:8765@evil.example", "evil.example#localhost"):
        assert client.get("/", headers={"host": bad}).status_code == 400, bad
    assert client.get("/", headers={"host": "localhost:18765"}).status_code == 200  # loopback on any port (port-forward)
    assert TestClient(web.app).get("/", headers={"host": "localhost:18765"}).status_code == 403  # still needs a session
    fresh = TestClient(web.app, follow_redirects=False)
    assert fresh.get(f"/?token={web.ENTRY}").status_code == 403  # already used once
    assert fresh.post("/login", data={"token": web.ENTRY}).status_code == 403
    assert fresh.get("/").status_code == 403


def test_session_cookie_flags_and_security_headers(client):
    cookie = _session["cookie"]
    assert cookie.startswith(web.COOKIE.lower() + "=") and web.COOKIE != "weave"  # per instance: tenants on one host
    other = TestClient(web.app)
    other.cookies.set("weave", cookie.split(";")[0].split("=", 1)[1])  # the right value under the old shared name
    assert other.get("/").status_code == 403
    assert "httponly" in cookie and "samesite=strict" in cookie
    h = client.get("/").headers
    assert "default-src 'none'" in h["content-security-policy"] and h["x-frame-options"] == "DENY"


def test_posts_need_csrf_and_same_origin(client):
    login(client)
    assert client.post("/admin/kill-all/on").status_code == 422
    assert client.post("/admin/kill-all/on", data={"csrf": "x" * 64}).status_code == 403
    tok = web._mac("csrf")
    assert client.post("/admin/kill-all/on", data={"csrf": tok}, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert client.post("/admin/kill-all/on", data={"csrf": tok}, headers={"origin": "http://evil.example"}).status_code == 403
    assert db.setting("kill_all") != "1"


def test_model_and_user_text_is_escaped(client):
    login(client)
    cid = time.strftime("%y%m%d") + "-" + uuid.uuid4().hex[:6]
    evil = "<script>alert(1)</script>"
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,cis,note) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (cid, evil, "k8s-linux", "await_g1", 0, 0, evil, "s.md", "h" * 64, evil,
                                               json.dumps({**CIS, "feature": evil, "requirements": [{"id": evil, "text": evil}],
                                                           "acceptance": [{"requirement": evil, "given": 1, "when": [], "then": None}]}), evil))
    for path in ("/", f"/change/{cid}", "/live", "/audit"):
        body = client.get(path).text
        assert "<script>alert" not in body, path


def test_console_survives_odd_model_shapes(client, monkeypatch):
    """Models can return any JSON shape; it is normalised at intake and every gate page still renders."""
    login(client)
    odd = {"requirements": [{"id": "R1"}, "restore one pvc", {"id": "R1", "text": "dup id", "must": "no"}, 7],
           "acceptance": "nope", "constraints": [None, "keep REST v1", {"text": ["x"]}], "out_of_scope": [{}],
           "entities": "PvcRestorer", "questions": "why?", "warnings": [1, None], "change_type": "DROP TABLE"}
    plan = {"tasks": [{"id": None, "agent": "development", "files": "src/x.py"}, {"agent": "hacker"}, "t"],
            "contracts": ["restore_one(id) -> str", {"semantics": 3}], "risks": "r"}

    def model(m, system, msgs):
        return json.dumps(odd if "quarantined extractor" in system else {"actions": [{"tool": "finish", "args": plan}]}), 1, 1, 0.0
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, model)
    cid = orchestrator.submit("spec.txt", b"Restore one PVC by name.", cell_id="k8s-linux")  # odd CIS names no workload
    ch = wait(cid)
    assert ch["status"] == "await_g1", ch["note"]
    assert [r["id"] for r in ch["cis"]["requirements"]] == ["R1", "R2"] and ch["cis"]["change_type"] == "feature"
    assert client.get(f"/change/{cid}").status_code == 200
    orchestrator.approve_g1(cid)
    ch = wait(cid)
    assert ch["status"] == "await_g2" and ch["plan"]["tasks"][0]["files"] == ["src/x.py"]
    assert client.get(f"/change/{cid}").status_code == 200
    orchestrator.reject(cid, "cleanup")


# ---- policy / workspace bypasses --------------------------------------------------------------------------------

BAD_WRITES = ["src/../tests/x.py", "src/../../outside.py", "Src/restore/../../x.py", "src/.env.", "src/.ENV",
              ".GIT/config", "src/con.py", "src/restore/NUL", "src/restore/aux.txt", "src/restore/x.py\t",
              "src/restore/x.py:hidden", "src/restore/x.py.", "src/.env /x.py", "\\\\server\\share\\x.py",
              "src\\..\\..\\x.py", "src/restore/../../.git/config", ".git/hooks/pre-commit", "src/.env",
              "src/restore/.git/config", "C:x.py", "/etc/passwd", "src/restore/k8s/../../../tests/t.py", "src/\x00x.py"]


GOOD_WRITES = ["src/restore/k8s/pvc.py", "./src/restore/new_module.py", "src\\restore\\x.py", "src/restore/v1.2/x.py"]


@pytest.mark.parametrize("path", GOOD_WRITES)
def test_normal_paths_still_work(cell, path):
    assert policy.check("development", "write_file", {"path": path}, {"id": "x", "ceiling": 3}, cell).allowed, path


@pytest.mark.parametrize("path", BAD_WRITES)
def test_development_cannot_write_outside_its_scope(cell, path):
    d = policy.check("development", "write_file", {"path": path}, {"id": "x", "ceiling": 3}, cell)
    assert not d.allowed, (path, d)


def test_empty_path_means_repo_root_for_reads_but_never_writes(cell):
    ch = {"id": "x", "ceiling": 3}
    assert policy.check("planner", "list_files", {"path": ""}, ch, cell).allowed
    assert policy.check("validator", "list_files", {"path": "  "}, ch, cell).allowed
    assert not policy.check("development", "write_file", {"path": ""}, ch, cell).allowed


def test_symlink_inside_worktree_cannot_escape(cell, tmp_path):
    wt = tmp_path / "wt"
    (wt / "src").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = wt / "src" / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except OSError:
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
        if r.returncode:
            pytest.skip("cannot create a symlink or junction here")
    with pytest.raises(workspace.WorkspaceError):
        workspace.write_file(wt, "src/link/evil.py", "x")
    assert not (outside / "evil.py").exists()


def test_search_pattern_cannot_inject_git_options(cell):
    out = workspace.search_code(cell["repo"], "--output=pwned.txt")
    assert not (Path(cell["repo"]) / "pwned.txt").exists()
    assert "no matches" in out or out


# ---- hostile model output ----------------------------------------------------------------------------------------

def test_garbage_model_output_escalates_instead_of_crashing(cell, monkeypatch):
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: ("I refuse to emit JSON", 10, 10, 0.0))
    ch = wait(orchestrator.submit("spec.txt", b"Restore one PVC by name."))
    assert ch["status"] == "escalated" and "valid JSON" in ch["note"]


def test_secrets_never_reach_the_model_and_are_scrubbed_from_output(cell, monkeypatch):
    seen = []

    def model(m, system, msgs):
        seen.append(system + json.dumps(msgs))
        return json.dumps({**CIS, "feature": "use ghp_" + "a" * 36 + " for auth"}), 10, 10, 0.0
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, model)
    cid = orchestrator.submit("spec.txt", b"Restore one PVC. The key is AKIAABCDEFGHIJKLMNOP, password = hunter2hunter2")
    ch = wait(cid)
    assert seen and not any("AKIAABCDEFGHIJKLMNOP" in s or "hunter2hunter2" in s for s in seen)
    t = db.one("SELECT completion, guardrails FROM traces WHERE change_id=?", (cid,))
    assert "ghp_" not in t["completion"] and "REDACTED" in ch["cis"]["feature"]
    g = json.loads(t["guardrails"])
    assert "AWS access key" in g["input_secrets_redacted"] and g["output_secrets_redacted"]


def test_budget_is_enforced(cell, monkeypatch):
    def model(m, system, msgs):
        if "quarantined extractor" in system:
            return json.dumps(CIS), 10, 10, 0.01
        return json.dumps({"actions": [{"tool": "list_files", "args": {}}]}), 10, 10, 100.0  # one call blows the budget
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, model)
    cid = orchestrator.submit("spec.txt", b"Restore one PVC by name.")
    wait(cid)
    orchestrator.approve_g1(cid)
    ch = wait(cid)
    assert ch["status"] == "escalated" and "budget" in ch["note"]
    assert db.one("SELECT COUNT(*) n FROM traces WHERE change_id=? AND agent='planner'", (cid,))["n"] == 1


def test_pause_blocks_model_calls_until_resumed(cell, monkeypatch):
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: ("{}", 1, 1, 0.0))
    cid = "p-" + uuid.uuid4().hex[:6]
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,paused) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,1)", (cid, "t", "k8s-linux", "building", 0, 0, "me", "s", "h", "m"))
    done = threading.Event()
    threading.Thread(target=lambda: (gateway.call(cid, "development", "s", [{"role": "user", "content": "x"}]), done.set()),
                     daemon=True).start()
    assert not done.wait(1.5)
    orchestrator.pause(cid, False)
    assert done.wait(5)


def test_kill_while_paused_stops_the_call(cell, monkeypatch):
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: ("{}", 1, 1, 0.0))
    cid = "k-" + uuid.uuid4().hex[:6]
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,paused) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,1)", (cid, "t", "k8s-linux", "building", 0, 0, "me", "s", "h", "m"))
    err = []
    t = threading.Thread(target=lambda: err.append(pytest.raises(gateway.Killed, gateway.call, cid, "x", "s",
                                                                 [{"role": "user", "content": "x"}])), daemon=True)
    t.start()
    db.run("UPDATE changes SET killed=1 WHERE id=?", (cid,))
    t.join(5)
    assert err and not t.is_alive()


# ---- races and idempotency ---------------------------------------------------------------------------------------

def test_gate_cannot_be_passed_twice(cell, monkeypatch):
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: (json.dumps(CIS), 10, 10, 0.0))
    cid = orchestrator.submit("spec.txt", b"Restore one PVC by name.")
    wait(cid)
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: (json.dumps({"actions": []}), 1, 1, 0.0))
    orchestrator.approve_g1(cid)
    with pytest.raises(orchestrator.GateError):
        orchestrator.approve_g1(cid)
    orchestrator.kill(cid)
    wait(cid)


def test_ceiling_can_only_be_lowered(cell, monkeypatch):
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: (json.dumps(CIS), 10, 10, 0.0))
    cid = orchestrator.submit("spec.txt", b"Restore one PVC by name.")
    ch = wait(cid)
    with pytest.raises(orchestrator.GateError):
        orchestrator.approve_g1(cid, ch["ceiling"] + 1)
    orchestrator.reject(cid, "test cleanup")


def test_concurrent_changes_keep_the_audit_chain_intact(cell, monkeypatch):
    def model(m, s, msgs):
        time.sleep(0.05)
        return json.dumps(CIS), 10, 10, 0.0
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, model)
    ids = []
    ts = [threading.Thread(target=lambda: ids.append(orchestrator.submit("spec.txt", b"Restore one PVC by name."))) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(set(ids)) == 6
    assert all(wait(c)["status"] == "await_g1" for c in ids)
    assert audit.verify()[0]


def test_worktree_creation_is_idempotent_after_a_crash(cell):
    cid = "w-" + uuid.uuid4().hex[:6]
    first = workspace.create_worktree(cell, cid)
    second = workspace.create_worktree(cell, cid)  # resume_all re-runs the step that created it
    assert first == second


def test_live_flow_renders_escaped_without_scripts_or_inline_styles(client):
    """The 3D flow is server-rendered SVG: no script, no style attribute (the CSP allows neither), and agent text
    is escaped."""
    login(client)
    evil = '<script>alert(1)</script>"><img src=x onerror=alert(1)>'
    cid = time.strftime("%y%m%d") + "-" + uuid.uuid4().hex[:6]
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,cis) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (cid, evil, "k8s-linux", "building", 0, 0, "me", "s.md", "h" * 64, "m",
                                              json.dumps(CIS)))
    db.run("INSERT INTO runs(id,change_id,cell,agent,task,tier,model,level,status,started,last_action,subscriptions) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (uuid.uuid4().hex[:12], cid, "k8s-linux", "test", evil, "default", "m", 3,
                                               "running", time.time(), evil, "[]"))
    for path in (f"/change/{cid}/flow", f"/change/{cid}"):
        r = client.get(path)
        assert r.status_code == 200 and 'class="flow3d"' in r.text
        assert "<script" not in r.text and "<img" not in r.text and " style=" not in r.text
    flow = client.get(f"/change/{cid}/flow").text
    assert "fl-run" in flow and "What can happen next" in flow and "Commit" in flow
    db.run("UPDATE runs SET status='finished' WHERE change_id=?", (cid,))
    db.run("UPDATE changes SET status='rejected' WHERE id=?", (cid,))


def test_rag_page_and_retrievals_render_escaped(client):
    """The RAG page and the change's retrieval card show agent queries and design-doc titles, both untrusted: they
    must be escaped, with no script and no style attribute. Agents holding search_designs get a RAG tag."""
    from weave.control import audit
    login(client)
    evil = '<script>alert(1)</script>"><img src=x onerror=alert(1)>'
    cid = time.strftime("%y%m%d") + "-" + uuid.uuid4().hex[:6]
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,cis) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (cid, "rag", "k8s-linux", "reviewing", 0, 0, "me", "s.md", "h" * 64, "m",
                                              json.dumps(CIS)))
    audit.record("security", "rag.retrieve", cid, query=evil, task="R0-security", run="r1",
                 hits=[{"doc": "d1", "title": evil, "section": evil, "version": 1, "score": 3.2}])
    for path in ("/rag", f"/rag?q={evil}", f"/change/{cid}"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "<script" not in r.text and "<img" not in r.text and " style=" not in r.text
    page = client.get("/rag").text
    assert "retrieval-augmented generation" in page and "Security Audit" in page and "&lt;script&gt;" in page
    assert "RAG: design-doc retrievals (1)" in client.get(f"/change/{cid}").text
    flow = client.get(f"/change/{cid}/flow").text
    assert flow.count('class="fl-rag"') == 5  # planner (both lanes), development, review, security
    db.run("UPDATE changes SET status='rejected' WHERE id=?", (cid,))


def test_escalation_panel_offers_approve_with_the_open_items(client, tmp_path):
    """An escalated change with a build shows Approve and merge next to Request changes, listing what the approval
    overrides (escaped: check names and findings are agent-influenced text). Without a build it points to Retry."""
    login(client)
    evil = '<script>alert(1)</script>'
    built, empty = (time.strftime("%y%m%d") + "-" + uuid.uuid4().hex[:6] for _ in range(2))
    for cid, wt in ((built, str(tmp_path)), (empty, "")):
        db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,cis,worktree) "
               "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (cid, "esc", "k8s-linux", "escalated", 0, 0, "me", "s.md", "h" * 64, "m",
                                                  json.dumps(CIS), wt))
    orchestrator.log(built, "orchestrator", "checks", {"round": 0, "passed": False, "files": [],
                                                       "results": [{"name": evil, "ok": False, "detail": "x"}]})
    page = client.get(f"/change/{built}").text
    assert "Override: approve and merge as it is" in page and f"/change/{built}/escalation/approve" in page
    assert "Send feedback and continue" in page and "Raise budget and continue" not in page  # budget 0: no limit
    assert "Check failed: &lt;script&gt;" in page and "<script" not in page and " style=" not in page
    page = client.get(f"/change/{empty}").text
    assert "Escalated before anything was built" in page and "/escalation/approve" not in page
    r = client.post(f"/change/{empty}/escalation/approve", data={"csrf": web._mac("csrf"), "comment": "ok"})
    assert "Nothing has been built yet" in r.text
    for cid in (built, empty):
        db.run("UPDATE changes SET status='rejected' WHERE id=?", (cid,))


def test_console_shows_who_is_signed_in(client, monkeypatch):
    import getpass
    from weave.cell import orchestrator
    monkeypatch.setenv("WEAVE_USER", "alice")
    assert orchestrator.human() == "alice" and "Signed in as <b>alice</b>" in client.get("/").text
    monkeypatch.setenv("WEAVE_USER", '<img src=x onerror=alert(1)>"bob')  # set by an operator, still never trusted
    assert orchestrator.human() == "img srcx onerroralert1bob"
    assert "<img" not in client.get("/").text
    monkeypatch.delenv("WEAVE_USER")
    assert orchestrator.human() == getpass.getuser()  # local runs: the OS account, as before
