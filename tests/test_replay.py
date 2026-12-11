"""Admin replay: a stored model call is sent again through the gateway, linked to the original, audited and guarded."""
import json
import time
import uuid

import pytest

from test_adversarial import client  # noqa: F401  (the shared logged-in console client)
from weave import config, db, web
from weave.cell import orchestrator
from weave.control import audit, gateway

ORIGINAL = "alpha\nbeta\n<script>alert(1)</script>"
REPLAYED = "alpha\ngamma\n<script>alert(1)</script>"


class FakeModel:
    """Answers the first call with ORIGINAL and every later one with REPLAYED; keeps what it was sent."""

    def __init__(self):
        self.calls = []

    def __call__(self, model, system, messages):
        if not system.startswith("You are the Development agent."):  # a background thread left by an earlier test
            raise gateway.GatewayError("stray call")
        self.calls.append((model, system, messages))
        return (ORIGINAL if len(self.calls) == 1 else REPLAYED), 100, 50, 0.01


@pytest.fixture
def fake(monkeypatch):
    f = FakeModel()
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, f)
    return f


def new_change(status="await_g3", **cols):
    cid = time.strftime("%y%m%d") + "-" + uuid.uuid4().hex[:6]
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,budget) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (cid, "t", "k8s-linux", status, 0, 0, "s", "s.md", "h", "x", 5.0))
    for k, v in cols.items():
        db.run(f"UPDATE changes SET {k}=? WHERE id=?", (v, cid))
    return cid


def original_trace(cid, fake):
    """A real gateway call, so the stored prompt is exactly what the gateway stores (redacted, JSON messages)."""
    gateway.call(cid, "development", "You are the Development agent. password=hunter2hunter2", [{"role": "user", "content": "do it"}])
    return db.one("SELECT * FROM traces WHERE change_id=?", (cid,))


def replay(client, tid, **form):
    return client.post(f"/trace/{tid}/replay", data={"csrf": web._mac("csrf"), **form})


def test_replay_creates_a_linked_trace_and_an_audit_event(client, cell, fake):
    cid = new_change()
    t = original_trace(cid, fake)
    before = db.one("SELECT * FROM changes WHERE id=?", (cid,))
    r = replay(client, t["id"], tier="high")
    assert r.status_code == 303
    new = db.one("SELECT * FROM traces WHERE id=?", (r.headers["location"].rsplit("/", 1)[1],))
    assert (new["replay_of"], new["agent"], new["change_id"], new["model"]) == (t["id"], "admin_replay", cid, config.MODEL_TIERS["high"])
    assert new["system"] == t["system"] and new["prompt"] == t["prompt"] and new["completion"] == REPLAYED
    # what left the process is the stored, already redacted prompt, and nothing else
    model, system, messages = fake.calls[1]
    assert model == config.MODEL_TIERS["high"] and system == t["system"] and messages == json.loads(t["prompt"])
    assert "hunter2" not in system
    # charged to the same change; the change keeps its state
    after = db.one("SELECT * FROM changes WHERE id=?", (cid,))
    assert after["status"] == before["status"] == "await_g3" and after["spent"] == pytest.approx(before["spent"] + 0.01)
    # audited: the human's admin.replay names the original, and the gateway's model.call is there too
    evs = audit.events(cid)
    rep = [ev for ev in evs if ev["kind"] == "admin.replay"]
    assert len(rep) == 1 and rep[0]["actor"] == orchestrator.human()
    assert rep[0]["data"]["trace"] == t["id"] and rep[0]["data"]["tier"] == "high"
    assert [ev["data"]["trace"] for ev in evs if ev["kind"] == "model.call" and ev["actor"] == "admin_replay"] == [new["id"]]


def test_replay_defaults_to_the_original_tier(client, cell, fake):
    cid = new_change()
    t = original_trace(cid, fake)
    new = replay(client, t["id"]).headers["location"].rsplit("/", 1)[1]
    assert db.one("SELECT model FROM traces WHERE id=?", (new,))["model"] == t["model"]


def test_trace_page_shows_the_form_both_completions_and_an_escaped_line_diff(client, cell, fake):
    cid = new_change()
    t = original_trace(cid, fake)
    assert f'action="/trace/{t["id"]}/replay"' in client.get(f"/trace/{t['id']}").text
    new = replay(client, t["id"]).headers["location"]
    page = client.get(new).text
    assert f'href="/trace/{t["id"]}"' in page and "original completion" in page and "replayed completion" in page
    assert '<div class="del"><pre>-beta</pre></div>' in page and '<div class="add"><pre>+gamma</pre></div>' in page
    assert "<script>alert" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert new.rsplit("/", 1)[1] in client.get(f"/trace/{t['id']}").text  # the original lists its replays


def test_identical_completions_say_so(client, cell, monkeypatch):
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: ("same", 1, 1, 0.0))
    cid = new_change()
    gateway.call(cid, "development", "sys", [{"role": "user", "content": "hi"}])
    t = db.one("SELECT id FROM traces WHERE change_id=?", (cid,))
    page = client.get(replay(client, t["id"]).headers["location"]).text
    assert "identical" in page


def test_replay_is_refused_under_the_kill_switch(client, cell, fake):
    cid = new_change()
    t = original_trace(cid, fake)
    db.run("UPDATE changes SET killed=1 WHERE id=?", (cid,))
    r = replay(client, t["id"])
    assert r.status_code == 400 and "kill" in r.text.lower()
    assert len(fake.calls) == 1 and db.one("SELECT COUNT(*) n FROM traces WHERE replay_of=?", (t["id"],))["n"] == 0
    assert not [ev for ev in audit.events(cid) if ev["kind"] == "admin.replay"]

    db.run("UPDATE changes SET killed=0 WHERE id=?", (cid,))
    db.set_setting("kill_all", "1")
    try:
        r = replay(client, t["id"])
        assert r.status_code == 400 and len(fake.calls) == 1
    finally:
        db.set_setting("kill_all", "0")


def test_replay_needs_a_valid_csrf_token(client, cell, fake):
    cid = new_change()
    t = original_trace(cid, fake)
    url = f"/trace/{t['id']}/replay"
    assert client.post(url).status_code == 422
    assert client.post(url, data={"csrf": "x" * 64}).status_code == 403
    assert client.post(url, data={"csrf": web._mac("csrf")}, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert client.post(url, data={"csrf": web._mac("csrf")}, headers={"origin": "http://evil.example"}).status_code == 403
    assert len(fake.calls) == 1


def test_replay_obeys_the_budget(client, cell, fake):
    cid = new_change()
    t = original_trace(cid, fake)
    db.run("UPDATE changes SET budget=0.001 WHERE id=?", (cid,))
    r = replay(client, t["id"])
    assert r.status_code == 400 and "budget" in r.text and len(fake.calls) == 1


def test_replay_refuses_what_it_cannot_do_safely(client, cell, fake):
    cid = new_change()
    t = original_trace(cid, fake)
    assert replay(client, t["id"], tier="enormous").status_code == 400
    assert replay(client, "0" * 16).status_code == 404 and replay(client, "../etc").status_code == 404
    assert replay(client, t["id"][:-1] + "g").status_code == 404
    paused = new_change(paused=1)
    gateway._record(paused, "development", "m", "default", "", "sys", json.dumps([{"role": "user", "content": "hi"}]), "c", 1, 1, 0.0, {})
    pt = db.one("SELECT id FROM traces WHERE change_id=?", (paused,))
    assert replay(client, pt["id"]).status_code == 400  # a paused change would block the call forever
    blocks = new_change()
    gateway._record(blocks, "development", "m", "default", "", "sys",
                    json.dumps([{"role": "user", "content": [{"type": "text", "text": "hi"}]}]), "[]", 1, 1, 0.0, {})
    bt = db.one("SELECT id FROM traces WHERE change_id=?", (blocks,))
    assert replay(client, bt["id"]).status_code == 400
    assert len(fake.calls) == 1
