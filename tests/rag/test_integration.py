"""The knowledge service inside WEAVE: agent Context step, search_knowledge tool, intake grounding, merge re-index.
Real Postgres, a real git repo as the cell, the fake embedder, and WEAVE's real policy engine and audit log."""
import hashlib
import json
import uuid

import pytest
from llama_index.core.schema import NodeRelationship, RelatedNodeInfo, TextNode

from weave import db
from weave.cell import agents
from weave.control import audit, gateway, policy
from weave.rag.integration import NO_MATCH, UNAVAILABLE, WeaveKnowledge, set_knowledge
from weave.rag.service import KnowledgeService
from weave.rag.settings import VectorTableSettings

from .fakes import DIM, GitFixture, bag_of_words, fake_embedder

OIDC = '"""OIDC discovery."""\nISSUER = "https://auth.example.com"\n\n\ndef discovery_document() -> dict:\n' \
       '    return {"issuer": ISSUER, "jwks_uri": f"{ISSUER}/.well-known/jwks.json"}\n'
MAIN = "def healthz():\n    return {'status': 'ok'}\n"


@pytest.fixture
def repo(tmp_path):
    r = GitFixture(tmp_path / "auth-service")
    r.commit("initial", {"app/oidc.py": OIDC, "app/main.py": MAIN, "README.md": "# auth-service\n\nIssues tokens.\n"})
    r.git("checkout", "-q", "-b", "develop")
    r.commit("runbook", {"docs/runbook.md": "# Runbook\n\nRotate the jwks signing keys monthly.\n"})
    r.git("checkout", "-q", "main")
    return r


@pytest.fixture
def cell(repo):
    return {"id": "auth-service", "repo": repo.path, "base_branch": "main", "workload": "Authentication",
            "platform": "Python service", "max_level": 3, "scope": {"development": ["app/**"], "test": ["tests/**"]}}


@pytest.fixture
def kn(migrated_db, cell):
    svc = KnowledgeService(migrated_db.settings, table=VectorTableSettings(table_name="integ_test", embed_dim=DIM),
                           embedder=fake_embedder(), use_reranker=False, audit=audit.record,
                           count_tokens=lambda s: len(s.split()))
    k = WeaveKnowledge(factory=lambda: svc, enabled=True)
    assert k.sync_cell(cell).mode == "full"
    set_knowledge(k)
    yield k
    set_knowledge(None)
    svc.close()


def change_id():
    return "t-" + uuid.uuid4().hex[:8]


# ---- Context step ------------------------------------------------------------------------------------------------

def test_context_is_scoped_cited_and_marked_untrusted(kn, cell, repo):
    block = kn.context(cell, "where is the jwks uri of the discovery document", "development:r1", "c1")
    assert block.startswith('<untrusted_data source="the WEAVE knowledge service (repository content)">')
    assert f"### auth-service@main app/oidc.py:1-6 @ {repo.head('main')[:10]} (discovery_document)" in block
    assert "Runbook" not in block  # develop-only doc: the cell's own repo is searched on its base branch


def test_context_is_empty_rather_than_failing(cell):
    def broken():
        raise RuntimeError("postgres down")
    assert WeaveKnowledge(factory=broken, enabled=True).context(cell, "anything", "planner:r1") == ""


def test_policy_hidden_paths_never_reach_an_agent(kn, cell):
    n = TextNode(id_=str(uuid.uuid4()), text="signing key rotation secret material", embedding=bag_of_words(
        "path: app/secrets/keys.py\n\nsigning key rotation secret material"),
        metadata={"repo": "auth-service", "branch": "main", "path": "app/secrets/keys.py", "source": "code",
                  "access_class": "normal", "start_line": 1, "end_line": 1, "symbol": "", "language": "python",
                  "commit_sha": "a" * 40})
    n.relationships[NodeRelationship.SOURCE] = RelatedNodeInfo(node_id="auth-service:main:app/secrets/keys.py")
    kn.service.table.store.add([n])  # as if an older index had let it in
    hits = kn.search(cell, "signing key rotation secret material", "review:r1")
    assert hits is not None and all(h.path != "app/secrets/keys.py" for h in hits)


# ---- search_knowledge tool ---------------------------------------------------------------------------------------

def run_for(cell, agent, cid):
    return agents.Run({"id": cid, "ceiling": 3}, cell, agent, "t", cell["repo"])


def test_tool_is_policy_checked_and_audited_with_the_change(kn, cell):
    cid = change_id()
    out = agents.dispatch(run_for(cell, "planner", cid), "search_knowledge", {"query": "discovery document issuer"})
    assert "auth-service@main app/oidc.py" in out
    kinds = [(e["actor"], e["kind"]) for e in audit.events(cid)]
    assert ("planner", "tool.call") in kinds
    assert any(actor.startswith("planner:") and kind == "rag.search" for actor, kind in kinds)


def test_tool_is_denied_to_the_quarantined_spec_analyst(kn, cell):
    out = agents.dispatch(run_for(cell, "spec_analyst", change_id()), "search_knowledge", {"query": "issuer"})
    assert out.startswith("DENIED by policy rule tool.allowlist")


@pytest.mark.parametrize("agent", ["planner", "development", "review", "validator"])
def test_knowledge_agents_are_offered_the_tool(agent):
    assert "search_knowledge(query" in agents._system("role", agent, "{}", 1)


@pytest.mark.parametrize("agent", ["test", "spec_analyst", "broadcast"])
def test_test_and_tool_less_agents_are_not_offered_the_tool(agent):
    assert "search_knowledge" not in agents._system("role", agent, "{}", 1)


def test_tool_is_denied_to_the_test_agent(kn, cell):
    cid = change_id()
    out = agents.dispatch(run_for(cell, "test", cid), "search_knowledge", {"query": "issuer"})
    assert out.startswith("DENIED by policy rule tool.allowlist")
    assert [e["kind"] for e in audit.events(cid)] == ["policy.deny"]  # denied before any search ran


@pytest.mark.parametrize("agent,offered", [("planner", True), ("development", True), ("test", False)])
def test_deep_agent_runtime_offers_the_tool_only_where_policy_allows(cell, agent, offered):
    from weave.graph import deep_agent
    allowed = set(policy.rules()["agents"][agent]["tools"])
    names = {t.name for t in deep_agent.weave_tools(run_for(cell, agent, change_id()), allowed)}
    assert ("search_knowledge" in names) is offered


def events_by_kind(cid):
    return {e["kind"]: e for e in audit.events(cid)}


def test_tool_audit_links_query_hash_found_hits_and_given_passages(kn, cell):
    cid, query = change_id(), "discovery document issuer"
    agents.dispatch(run_for(cell, "planner", cid), "search_knowledge", {"query": query})
    ev = events_by_kind(cid)
    sha = hashlib.sha256(query.encode()).hexdigest()
    call, search, packed = ev["tool.call"]["data"], ev["rag.search"]["data"], ev["rag.packed"]["data"]
    assert call["args"] == {"query_chars": len(query), "query_sha256": sha}  # text stays out of the permanent log
    assert query not in json.dumps([call, search, packed])
    assert search["query_sha256"] == sha and search["purpose"] == "tool" and search["repos"] == ["auth-service"]
    assert len(search["hits"]) == len(search["scores"]) == len(search["fused_ranks"]) >= 1
    assert search["fused_ranks"] == sorted(search["fused_ranks"])  # no re-ranker for agents: fusion order
    assert packed["purpose"] == "tool" and packed["given"][0].startswith("auth-service@main app/oidc.py")
    assert set(packed["given"]) <= set(search["hits"]) and packed["tokens"] <= packed["budget"]


def test_tool_can_search_another_branch_and_rejects_bad_filters(kn, cell):
    run = run_for(cell, "development", change_id())
    assert agents.dispatch(run, "search_knowledge", {"query": "rotate jwks keys", "branch": "develop"}) == NO_MATCH
    kn.service.ingestor.ingest_branch("auth-service", "develop", cell_repo_head(cell, "develop"), git_for(cell))
    assert "docs/runbook.md" in agents.dispatch(run, "search_knowledge", {"query": "rotate jwks keys", "branch": "develop"})
    assert agents.dispatch(run, "search_knowledge", {"query": "x", "repo": "a' OR '1'='1"}).startswith("(invalid search")
    assert agents.dispatch(run, "search_knowledge", {"query": ""}).startswith("(invalid search")
    assert agents.dispatch(run, "search_knowledge", {"query": "anything", "repo": "payments-api"}) == NO_MATCH


def test_tool_says_unavailable_instead_of_failing(cell):
    calls = []

    def broken():
        calls.append(1)
        raise RuntimeError("postgres down")
    k = WeaveKnowledge(factory=broken, enabled=True)
    assert k.tool(cell, {"query": "issuer"}, "development:r1") == UNAVAILABLE
    assert k.tool(cell, {"query": "issuer"}, "development:r1") == UNAVAILABLE
    assert calls == [1]  # not retried on every call; again after config.RAG_RETRY_S


def test_disabled_never_connects(cell):
    k = WeaveKnowledge(factory=lambda: pytest.fail("must not connect"), enabled=False)
    assert k.service is None and k.context(cell, "q", "a") == "" and k.sync_cell(cell) is None


# ---- run_agent: the Context step happens before the first model call -------------------------------------------

def test_run_agent_puts_retrieved_context_in_front_of_the_task(kn, cell, monkeypatch):
    seen = []

    def model(change_id, agent, system, messages, tier="default", required=(), run_id=""):
        seen.append(messages[0]["content"])
        return {"thought": "done", "actions": [{"tool": "finish", "args": {"summary": "ok"}}]}
    monkeypatch.setattr(gateway, "call_json", model)
    cid = change_id()
    agents.run_agent(agents.Run({"id": cid, "ceiling": 3}, cell, "development", "T1", cell["repo"]), "role",
                     "YOUR TASK: add token_endpoint", "{}", context_query="discovery document jwks issuer")
    assert seen[0].startswith("YOUR TASK: add token_endpoint\n\nKNOWLEDGE CONTEXT, retrieved for this task")
    assert "auth-service@main app/oidc.py:1-6" in seen[0] and "</untrusted_data>" in seen[0]
    agents.run_agent(agents.Run({"id": cid, "ceiling": 3}, cell, "development", "T2", cell["repo"]), "role",
                     "no retrieval", "{}")
    assert seen[1] == "no retrieval"
    ctx = [e["data"] for e in audit.events(cid) if e["kind"] in ("rag.search", "rag.packed")]
    assert {d["purpose"] for d in ctx} == {"context"}


def first_prompt(monkeypatch, cell, agent, cid):
    seen = []

    def model(change_id, agent, system, messages, tier="default", required=(), run_id=""):
        seen.append(messages[0]["content"])
        return {"thought": "done", "actions": [{"tool": "finish", "args": {"summary": "ok"}}]}
    monkeypatch.setattr(gateway, "call_json", model)
    agents.run_agent(agents.Run({"id": cid, "ceiling": 3}, cell, agent, "T1", cell["repo"]), "role", "TASK", "{}",
                     context_query="discovery document jwks issuer")
    return seen[0]


def test_context_step_obeys_policy_the_test_agent_gets_none(kn, cell, monkeypatch):
    cid = change_id()
    assert first_prompt(monkeypatch, cell, "test", cid) == "TASK"
    kinds = [e["kind"] for e in audit.events(cid)]
    assert "rag.search" not in kinds and "rag.packed" not in kinds
    deny = next(e for e in audit.events(cid) if e["kind"] == "policy.deny")
    assert deny["data"]["step"] == "context" and deny["data"]["rule"] == "tool.allowlist"


def test_context_step_obeys_the_kill_switch(kn, cell, monkeypatch):
    cid = change_id()
    db.set_setting("kill_all", "1")
    try:
        assert first_prompt(monkeypatch, cell, "development", cid) == "TASK"
    finally:
        db.set_setting("kill_all", "0")
    assert any(e["kind"] == "policy.deny" and e["data"]["rule"] == "kill.switch" for e in audit.events(cid))
    assert not any(e["kind"] == "rag.search" for e in audit.events(cid))


# ---- intake grounding ----------------------------------------------------------------------------------------------

def test_grounding_lists_cited_passages_for_the_cis(kn, cell):
    cis = {"feature": "Advertise the token endpoint in the discovery document",
           "requirements": [{"text": "discovery document includes token_endpoint under the issuer"}]}
    g = kn.grounding(cell, cis, "c1")
    assert g and g[0]["path"] == "app/oidc.py" and g[0]["citation"].startswith("auth-service@main app/oidc.py")
    json.dumps(g)  # stored in the CIS as JSON


# ---- merge re-index: the index follows the cell's main --------------------------------------------------------------

def test_index_follows_local_merges_on_the_cell_base_branch(kn, cell, repo):
    assert kn.sync_cell(cell).mode == "unchanged"
    repo.commit("Merge weave/c1: token endpoint", {"app/oidc.py": OIDC.replace('"jwks_uri"', '"token_endpoint": '
                                                                              'f"{ISSUER}/oauth2/token", "jwks_uri"')})
    r = kn.sync_cell(cell)
    assert (r.mode, r.files_indexed, r.commit) == ("incremental", 1, repo.head("main"))
    assert "token_endpoint" in kn.context(cell, "token endpoint discovery", "review:r1")
    assert any(e["kind"] == "rag.reindexed" and e["data"]["cell"] == "auth-service" for e in audit.events(""))


def cell_repo_head(cell, branch):
    from weave.rag.gitsource import GitRepo
    return GitRepo(cell["id"], cell["repo"]).run("rev-parse", branch).decode().strip()


def git_for(cell):
    from weave.rag.gitsource import GitRepo
    return GitRepo(cell["id"], cell["repo"])


# ---- change events ------------------------------------------------------------------------------------------------

def test_index_changes_have_their_own_topic_not_the_code_graph_one():
    from weave.control import bus
    from weave.rag.cli import _publish_change
    _publish_change("auth-service", "main", "a" * 40, ["app/oidc.py"])
    ev = bus.read(0, topic_prefix="rag.index.changed", limit=1000)[-1]
    assert ev["payload"] == {"source": "rag", "repo": "auth-service", "branch": "main", "sha": "a" * 40,
                             "files": ["app/oidc.py"]}
    assert not any(e["payload"].get("source") == "rag" for e in bus.read(0, topic_prefix="kg.node.changed", limit=1000))
