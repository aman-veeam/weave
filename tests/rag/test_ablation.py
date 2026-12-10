"""The knowledge ablation harness: variant policies, isolated environments, consent before spending, the report."""
import tomllib
from pathlib import Path

import pytest

from weave import config
from weave.rag import ablation
from weave.rag.ablation import RunResult

BASE = config.POLICY_FILE.read_text(encoding="utf-8")
KNOWLEDGE_TOOLS = {"search_designs", "find_symbol", "callers_of"}


@pytest.mark.parametrize("variant", sorted(ablation.VARIANTS))
def test_variant_policy_removes_exactly_the_dropped_tools(variant):
    drop = set(ablation.VARIANTS[variant]["drop"])
    base, new = tomllib.loads(BASE), tomllib.loads(ablation.variant_policy(BASE, tuple(drop)))
    for agent, prof in base["agents"].items():
        assert new["agents"][agent]["tools"] == [t for t in prof["tools"] if t not in drop]
        assert new["agents"][agent]["max_level"] == prof["max_level"]
    assert new["autonomy"] == base["autonomy"] and new["paths"] == base["paths"] and new["risk"] == base["risk"]


def test_every_knowledge_source_has_an_off_switch():
    off = {t for v in ablation.VARIANTS.values() for t in v["drop"]}
    assert off == KNOWLEDGE_TOOLS
    assert not ablation.VARIANTS["no-code-rag"]["rag"] and not ablation.VARIANTS["none"]["rag"]
    assert ablation.VARIANTS["full"] == {"rag": True, "drop": ()}


def test_variant_policy_refuses_a_tool_it_cannot_remove():
    with pytest.raises(ValueError):
        ablation.variant_policy('[agents.a]\nmax_level = 1\ntools = ["find_symbol"]\n', ("find_symbol",))


def test_each_run_gets_its_own_home_keys_policy_and_rag_switch(tmp_path):
    env = ablation.environment("no-code-rag", tmp_path, tmp_path / "policy.toml", base={"PATH": "x", "WEAVE_RAG": "1"})
    assert env == {"PATH": "x", "WEAVE_HOME": str(tmp_path), "WEAVE_KEYS": str(tmp_path / "keys"),
                   "WEAVE_POLICY": str(tmp_path / "policy.toml"), "WEAVE_RAG": "0"}
    assert ablation.environment("full", tmp_path, tmp_path / "p", base={})["WEAVE_RAG"] == "1"


def test_nothing_runs_without_explicit_consent(tmp_path, monkeypatch):
    monkeypatch.setattr(ablation.subprocess, "run", lambda *a, **k: pytest.fail("must not start a run"))
    with pytest.raises(PermissionError, match="3 change runs = 1 spec"):
        ablation.run([Path("a.md")], ["full", "none", "no-designs"], 1, tmp_path)
    with pytest.raises(ValueError, match="unknown variants"):
        ablation.run([Path("a.md")], ["full", "turbo"], 1, tmp_path, confirm=True)


def test_report_aggregates_per_variant_in_a_fixed_order():
    rs = [RunResult("none", "s", 0, "escalated", 3, 4.0, 900, 600.0),
          RunResult("full", "s", 0, "await_g3", 1, 2.0, 1000, 120.0),
          RunResult("full", "s", 1, "await_g3", 2, 3.0, 2000, 240.0)]
    lines = ablation.report(rs).splitlines()
    assert lines[2] == "| full | 2 | 2/2 | 0 | 1.5 | 2.50 | 1500 | 3.0 |"
    assert lines[3] == "| none | 1 | 0/1 | 1 | 3.0 | 4.00 | 900 | 10.0 |"
    assert "noisy" in lines[-1]
