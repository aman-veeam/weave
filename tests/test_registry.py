"""Agent registry: a card per policy.toml agent, a version that follows the prompt and the policy, an audited change."""
import json

import pytest

from test_adversarial import client  # noqa: F401  (the shared logged-in console client)
from weave import config, db
from weave.cell import cells
from weave.control import audit, policy, registry


@pytest.fixture
def alt_policy(tmp_path, monkeypatch):
    """Point WEAVE at a copy of policy.toml with a new version and optional extra TOML (for example a [router] section)."""
    def use(version=None, extra=""):
        text = config.POLICY_FILE.read_text("utf-8")
        if version:
            text = text.replace(f'version = "{policy.rules()["version"]}"', f'version = "{version}"')
        f = tmp_path / "policy.toml"
        f.write_text(text + "\n" + extra, "utf-8")
        monkeypatch.setattr(config, "POLICY_FILE", f)
        policy._load.cache_clear()
    yield use
    monkeypatch.undo()
    policy._load.cache_clear()


def by_name(cs=None):
    return {c["name"]: c for c in (cs or registry.cards())}


def test_a_card_for_every_agent_in_policy_toml(cell):
    pol = policy.rules()
    cs = by_name()
    assert list(cs) == list(pol["agents"])
    for name, c in cs.items():
        assert c["max_level"] == pol["agents"][name]["max_level"]
        assert [t["tool"] for t in c["tools"]] == pol["agents"][name]["tools"]
        assert all(t["level"] == pol["autonomy"][t["tool"]] for t in c["tools"])
        assert c["kind"] in ("llm", "deterministic", "mixed") and c["role"] and c["description"] and c["input"] and c["output"]
        assert c["model"] == config.MODEL_TIERS[c["tier"]]
        assert set(c["write_scope"]) == set(cells.all_cells())
        assert c["version"] == f"{pol['version']}+{c['prompt_sha256'][:12]}" and len(c["prompt_sha256"]) == 64


def test_cards_describe_the_real_roles(cell):
    cs = by_name()
    assert cs["spec_analyst"]["tools"] == [] and cs["spec_analyst"]["output"] == ["requirements", "acceptance"]
    assert cs["development"]["write_scope"]["k8s-linux"] == ["src/**"] and cs["review"]["write_scope"]["k8s-linux"] == []
    assert cs["broadcast"]["kind"] == "mixed" and cs["broadcast"]["tier"] == "small"
    assert cs["review"]["output"] == ["verdict", "findings"]
    assert cs["planner"]["tier_by_risk"]["critical"] == "high"
    assert len({c["prompt_sha256"] for c in cs.values()}) == len(cs)  # every role has its own prompt


def test_an_agent_missing_from_the_registry_table_still_gets_a_card(alt_policy):
    alt_policy(extra='[agents.curator]\nmax_level = 1\ntools = ["read_file"]\n')
    c = by_name()["curator"]
    assert c["kind"] == "unknown" and c["tools"] == [{"tool": "read_file", "level": 0}] and c["output"] == []


def test_router_start_tier_comes_from_the_router_section(cell, alt_policy):
    start = policy.rules().get("router", {}).get("start", {})
    assert by_name()["development"]["router_start_tier"] == start.get("development", "")
    alt_policy()
    text = config.POLICY_FILE.read_text("utf-8")
    config.POLICY_FILE.write_text(text.replace('development = "default"', 'development = "small"', 1), "utf-8")
    policy._load.cache_clear()
    assert by_name()["development"]["router_start_tier"] == "small"


def test_version_changes_with_the_prompt(cell, monkeypatch):
    before = by_name()
    monkeypatch.setitem(registry.ROLES, "development", {**registry.ROLES["development"], "prompt": "a different prompt"})
    after = by_name()
    assert after["development"]["version"] != before["development"]["version"]
    assert all(after[n]["version"] == before[n]["version"] for n in before if n != "development")


def test_version_changes_with_the_policy_version(cell, alt_policy):
    before = by_name()
    alt_policy(version="2099-01-01.1")
    after = by_name()
    assert all(after[n]["version"].startswith("2099-01-01.1+") and after[n]["version"] != before[n]["version"] for n in before)
    assert all(after[n]["prompt_sha256"] == before[n]["prompt_sha256"] for n in before)


def registry_events():
    return [ev for ev in reversed(audit.events(None, 5000)) if ev["kind"] == "registry.changed"]


def test_registry_changed_is_audited_once_per_change(cell, monkeypatch):
    db.set_setting("registry_versions", "{}")
    n = len(registry_events())
    registry.sync_versions()
    assert len(registry_events()) == n + 1 and registry_events()[-1]["data"]["added"] == sorted(policy.rules()["agents"])
    registry.sync_versions()
    assert len(registry_events()) == n + 1  # nothing changed, nothing recorded

    old = by_name()["test"]["version"]
    monkeypatch.setitem(registry.ROLES, "test", {**registry.ROLES["test"], "prompt": "edited prompt"})
    registry.sync_versions()
    ev = registry_events()[-1]
    assert len(registry_events()) == n + 2 and list(ev["data"]["changed"]) == ["test"] and ev["data"]["changed"]["test"]["from"] == old
    assert json.loads(db.setting("registry_versions"))["test"] == ev["data"]["changed"]["test"]["to"]


def test_registry_page_and_api(client, cell):
    page = client.get("/registry")
    assert page.status_code == 200 and "<script" not in page.text
    for name, c in by_name().items():
        assert name in page.text and c["version"] in page.text
    assert '<a href="/registry">' in client.get("/").text  # the nav link
    api = client.get("/api/agents")
    assert api.status_code == 200 and [c["name"] for c in api.json()] == list(policy.rules()["agents"])
    assert api.json() == registry.cards()


def test_registry_page_escapes_everything(client, cell, monkeypatch):
    evil = "<script>alert(1)</script>"
    monkeypatch.setitem(registry.ROLES, "planner", {**registry.ROLES["planner"], "role": evil, "description": evil, "input": evil})
    page = client.get("/registry").text
    assert "<script>alert" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_registry_needs_the_login_cookie(client):
    from fastapi.testclient import TestClient

    from weave import web
    anon = TestClient(web.app, follow_redirects=False)
    assert anon.get("/registry").status_code == 403 and anon.get("/api/agents").status_code == 403
