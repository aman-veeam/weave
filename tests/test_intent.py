"""Intent qualifier, offline: a bag-of-words embedder replaces the Qwen model, and three small cells replace cells.toml."""
import hashlib
import json
import math
import re
import time
import uuid

import pytest

from weave import config, db
from weave.cell import cells, intake, intent
from weave.control import gateway, policy

REAL_EMBED = intent.embed


def fake_embed(texts):
    out = []
    for t in texts:
        v = [0.0] * 128
        for w in re.findall(r"[a-z0-9]+", t.lower()):
            v[int(hashlib.sha256(w.encode()).hexdigest(), 16) % 128] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        out.append([x / n for x in v])
    return out


def unavailable(texts):
    raise intent.Unavailable("no models")


@pytest.fixture
def three(tmp_path, monkeypatch):
    """Three cells with repos on disk; the embedder is the fake; no signed changes in the shared test database."""
    signed = db.rows("SELECT id, cis_hash FROM changes WHERE cis_hash != ''")
    db.run("UPDATE changes SET cis_hash='' WHERE cis_hash != ''")
    spec = {
        "auth-service": ("Authentication", "Python service", "Signs users in and issues login tokens",
                         "# auth-service\n\nIssues OIDC tokens and rotates signing keys.\n", ["app/main.py"]),
        "data-pipeline": ("Data pipeline", "Python batch jobs", "Nightly batch jobs that load the warehouse",
                          "# data-pipeline\n\nNightly ETL DAGs for the warehouse.\n", ["dags/warehouse_dag.py"]),
        "k8s-linux": ("Kubernetes", "Linux agent", "Restores persistent volume claims from backups",
                      "# k8s-restore\n\nRestore PVCs and namespaces.\n", ["src/restore/api.py"]),
    }
    found = {}
    for cid, (workload, platform, desc, readme, api) in spec.items():
        repo = tmp_path / cid
        repo.mkdir()
        (repo / "README.md").write_text(readme, encoding="utf-8")
        (repo / ".env").write_text("TOKEN=hunter2", encoding="utf-8")
        found[cid] = {"id": cid, "workload": workload, "platform": platform, "description": desc, "repo": repo,
                      "public_api": api, "scope": {"development": ["src/**"], "test": ["tests/**"]}}
    monkeypatch.setattr(cells, "all_cells", lambda: found)
    monkeypatch.setattr(cells, "get", lambda cid: found[cid])
    monkeypatch.setattr(intent, "embed", fake_embed)
    yield found
    db.run("DELETE FROM changes WHERE id LIKE 'h-%'")
    for r in signed:
        db.run("UPDATE changes SET cis_hash=? WHERE id=?", (r["cis_hash"], r["id"]))


def make_change(title="Spec", cell="", cis=None):
    return {"id": "i-" + uuid.uuid4().hex[:8], "title": title, "cell": cell, "cis": cis or {}}


def make_cis(feature, reqs=(), workload="", platform="", change_type="bugfix", **kw):
    return {"title": feature, "feature": feature, "workload": workload, "platform": platform, "change_type": change_type,
            "requirements": [{"id": f"R{i}", "text": r} for i, r in enumerate(reqs, 1)], "constraints": [], "entities": [], **kw}


def sign(cell, feature, n=1, signed=True, cid=None):
    """n past changes in a cell; signed ones have a CIS hash."""
    for _ in range(n):
        cis = json.dumps(make_cis(feature, ["Do " + feature]))
        db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,cis,cis_hash) "
               "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (cid or "h-" + uuid.uuid4().hex[:8], feature, cell, "merged", time.time(),
                                                   time.time(), "me", "s", "h", "m", cis, "abc" if signed else ""))


def audit_of(change_id):
    return [json.loads(r["data"]) for r in db.rows("SELECT data FROM audit WHERE change_id=? AND kind='intent.qualified' "
                                                   "ORDER BY seq", (change_id,))]


AUTH_FEATURE = "Rotate the signing keys that issue login tokens"
AUTH_REQS = ["Signing keys rotate every 30 days", "Old keys still verify tokens"]


# ---- profiles -----------------------------------------------------------------------------------------------------

def test_profile_holds_catalog_entry_and_repo_names(three):
    (three["auth-service"]["repo"] / "app").mkdir()
    p = intent.profile_text(three["auth-service"])
    assert "Authentication" in p and "Signs users in" in p and "app/main.py" in p and "src/**" in p
    assert "app/" in p and "README.md" in p and "rotates signing keys" in p
    assert ".env" not in p and "hunter2" not in p


def test_profile_of_a_cell_without_a_clone_is_the_catalog_entry(three, tmp_path):
    three["auth-service"]["repo"] = tmp_path / "not-cloned"
    assert "Signs users in" in intent.profile_text(three["auth-service"])


# ---- picking the cell -----------------------------------------------------------------------------------------------

def test_profile_similarity_picks_the_cell(three):
    ch = make_change()
    out = intent.qualify(ch, make_cis(AUTH_FEATURE, AUTH_REQS))
    assert out["cell"] == "auth-service" and out["method"] == "profile"
    assert out["margin"] >= policy.rules()["intent"]["min_margin"] and 0.5 < out["confidence"] <= 1
    s = out["scores"]
    assert set(s) == set(three) and s["auth-service"]["total"] > max(s["data-pipeline"]["total"], s["k8s-linux"]["total"])
    assert s["auth-service"]["history"] == 0 and s["auth-service"]["analyst"] == 0  # no history, no analyst guess
    assert audit_of(ch["id"])[0]["cell"] == "auth-service"


def test_history_decides_when_the_profiles_cannot(three):
    cis = make_cis("Frobnicate the widgets", ["Frobnicate every widget nightly"])
    assert intent.qualify(make_change(), cis) is None  # nothing in any profile resembles it
    sign("data-pipeline", "Frobnicate the widgets", 3)
    sign("auth-service", "Rotate keys", 2)
    ch = make_change()
    out = intent.qualify(ch, cis)
    assert out["cell"] == "data-pipeline" and out["method"] == "history+profile"
    assert out["scores"]["data-pipeline"]["history"] == pytest.approx(1.0, abs=0.35)
    assert out["scores"]["data-pipeline"]["history"] > out["scores"]["auth-service"]["history"]


def test_history_ignores_unsigned_changes_the_current_one_and_unknown_cells(three):
    ch = make_change()
    sign("data-pipeline", "Unsigned draft", 2, signed=False)
    sign("gone-cell", "Cell removed from cells.toml", 2)
    sign("data-pipeline", "The change being qualified", 1, cid=ch["id"])
    sign("data-pipeline", "Signed and kept", 1)
    assert [c for c, _ in intent._history(ch["id"], three)] == ["data-pipeline"]


def test_the_analysts_guess_counts_through_the_name_match(three):
    # No profile or history signal; only the analyst's workload guess separates the cells.
    out = intent.qualify(make_change(), make_cis("Frobnicate the widgets", workload="Data pipeline", platform="batch"))
    assert out["cell"] == "data-pipeline" and out["scores"]["data-pipeline"]["analyst"] == 1.0
    assert out["scores"]["auth-service"]["analyst"] == 0.0


def test_a_low_margin_means_no_pick(three, monkeypatch):
    # Every cell scores the same: the human chooses.
    monkeypatch.setattr(intent, "embed", lambda texts: [[1.0] + [0.0] * 127 for _ in texts])
    ch = make_change()
    assert intent.qualify(ch, make_cis(AUTH_FEATURE)) is None
    logged = audit_of(ch["id"])[0]
    assert logged["cell"] is None and logged["margin"] == 0 and logged["method"] == "profile"


def test_intake_asks_the_author_when_there_is_no_pick(three, monkeypatch, cell):
    monkeypatch.setattr(intent, "embed", lambda texts: [[1.0] + [0.0] * 127 for _ in texts])
    cis = {"title": "t", "workload": "", "platform": "", "feature": "f", "change_type": "feature",
           "requirements": [{"id": "R1", "text": "do it", "must": True, "source": ["S1"]}],
           "acceptance": [{"requirement": "R1", "given": "g", "when": "w", "then": "t", "source": ["S1"]}]}
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: (json.dumps(cis), 1, 1, 0.0))
    with pytest.raises(gateway.GatewayError, match="pick a cell"):
        intake.analyze({"id": "n-" + uuid.uuid4().hex[:6], "title": "t", "cell": "", "cis": {}, "spec_md": "Do it."})


# ---- rules around it -----------------------------------------------------------------------------------------------

def test_the_authors_cell_always_wins(three, monkeypatch):
    monkeypatch.setattr(intent, "embed", unavailable)  # nothing is scored, so nothing is embedded
    ch = make_change(cell="data-pipeline")
    out = intent.qualify(ch, make_cis(AUTH_FEATURE))
    assert out["cell"] == "data-pipeline" and out["method"] == "human" and out["scores"] == {} and out["margin"] is None
    assert audit_of(ch["id"])[0]["method"] == "human"


def test_the_authors_cell_wins_in_analyze(three, monkeypatch, cell):
    cis = {"title": "t", "workload": "Authentication", "platform": "Python service", "feature": AUTH_FEATURE,
           "change_type": "feature", "requirements": [{"id": "R1", "text": AUTH_FEATURE, "must": True, "source": ["S1"]}],
           "acceptance": [{"requirement": "R1", "given": "g", "when": "w", "then": "t", "source": ["S1"]}]}
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: (json.dumps(cis), 1, 1, 0.0))
    monkeypatch.setattr(cells, "all_cells", lambda: {"k8s-linux": cell, "auth-service": three["auth-service"]})
    monkeypatch.setattr(cells, "get", lambda cid: cell)
    out = intake.analyze({"id": "h-" + uuid.uuid4().hex[:6], "title": "t", "cell": "k8s-linux", "cis": {},
                          "spec_md": AUTH_FEATURE + "."})
    assert out["cell"] == "k8s-linux" and out["cis"]["intent"]["method"] == "human"


def test_a_redraft_requalifies_our_own_pick_but_keeps_the_authors(three):
    cis = make_cis(AUTH_FEATURE, AUTH_REQS)
    first = intent.qualify(make_change(), cis)
    assert first["cell"] == "auth-service"
    redraft = intent.qualify(make_change(cell="auth-service", cis={"intent": first}), cis)
    assert redraft["method"] == "profile"  # scored again, not mistaken for a human pick
    human = intent.qualify(make_change(cell="auth-service", cis={"intent": {"method": "human", "cell": "auth-service"}}), cis)
    assert human["method"] == "human"


def test_embeddings_unavailable_falls_back_to_the_name_match(three, monkeypatch):
    monkeypatch.setattr(intent, "embed", unavailable)
    ch = make_change()
    out = intent.qualify(ch, make_cis("Anything", workload="Kubernetes", platform="Linux agent"))
    assert out["cell"] == "k8s-linux" and out["method"] == "name-match" and out["scores"] == {}
    assert audit_of(ch["id"])[0]["method"] == "name-match"
    assert intent.qualify(make_change(), make_cis("Anything", workload="Quantum")) is None  # name match fails too


def test_the_default_embedder_is_unavailable_when_rag_is_off(three, monkeypatch):
    from weave.rag.integration import WeaveKnowledge, set_knowledge
    set_knowledge(WeaveKnowledge(enabled=False))
    try:
        with pytest.raises(intent.Unavailable):
            REAL_EMBED(["x"])
    finally:
        set_knowledge(None)


def test_one_cell_needs_no_scoring(three, monkeypatch):
    only = {"k8s-linux": three["k8s-linux"]}
    monkeypatch.setattr(cells, "all_cells", lambda: only)
    monkeypatch.setattr(intent, "embed", unavailable)
    out = intent.qualify(make_change(), make_cis("Anything"))
    assert out["cell"] == "k8s-linux" and out["method"] == "single-cell"


# ---- early risk hint ---------------------------------------------------------------------------------------------------

def test_risk_hint_from_simple_signals(three):
    k8s = three["k8s-linux"]
    hint = lambda cis: intent.risk_hint(k8s, cis, "title")[0]  # noqa: E731
    assert hint(make_cis("Fix a log typo", change_type="bugfix")) == "low"
    assert hint(make_cis("Add a flag", change_type="feature")) == "medium"
    assert hint(make_cis("Fix the password prompt", change_type="bugfix")) == "medium"
    assert hint(make_cis("Rotate the token signing credentials")) == "high"             # two security words
    assert hint(make_cis("Anything", change_type="security")) == "high"
    assert hint(make_cis("Change the response of src/restore/api.py")) == "high"        # public API named
    assert hint(make_cis("Change restore", entities=["restore_all"])) == "low"
    assert hint(make_cis("Fix", reqs=[f"r{i}" for i in range(6)])) == "medium"
    out = intent.qualify(make_change(), make_cis(AUTH_FEATURE, AUTH_REQS))
    assert out["risk_hint"] == "medium" and out["risk_hint_why"]


def test_the_hint_never_replaces_classify_risk():
    # intake keeps using classify_risk for ceiling and budget; the hint is only stored next to it
    import inspect
    src = inspect.getsource(intake.analyze)
    assert "classify_risk(cell, cis, imp)" in src and 'risk_hint' not in src


# ---- console ----------------------------------------------------------------------------------------------------------

def test_console_escapes_every_intent_value():
    from weave import console
    evil = "<script>alert(1)</script>"
    html = console._intent_html({"cell": evil, "method": evil, "margin": evil, "confidence": evil, "risk_hint": evil,
                                 "risk_hint_why": [evil], "scores": {evil: {"total": evil, "profile": evil, "history": evil,
                                                                              "analyst": evil}}})
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "not recorded" in console._intent_html(None) and "not recorded" in console._intent_html({"cell": None})
