"""Does each knowledge source change outcomes? Run the same specs with and without it and compare.

Variants switch sources off without touching the shared policy.toml: each run gets its own copy with tools removed
(WEAVE_POLICY), and WEAVE_RAG=0 turns off the code index (Context step and search_knowledge together).

    full            everything on
    no-code-rag     WEAVE_RAG=0
    no-designs      search_designs removed from every agent
    no-graph-tools  find_symbol and callers_of removed (intake still uses the graph: risk class is governance)
    none            all three off

Every run is a separate process with its own WEAVE_HOME and audit keys (config reads them once at import), drives
the change through G1 and G2 automatically, and stops at G3: nothing is ever merged. Real model calls cost money,
so `plan()` only prints what would run; `run(..., confirm=True)` is needed to spend it.
"""
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .. import config

VARIANTS: dict[str, dict] = {
    "full": {"rag": True, "drop": ()},
    "no-code-rag": {"rag": False, "drop": ()},
    "no-designs": {"rag": True, "drop": ("search_designs",)},
    "no-graph-tools": {"rag": True, "drop": ("find_symbol", "callers_of")},
    "none": {"rag": False, "drop": ("search_designs", "find_symbol", "callers_of")},
}
DONE = ("await_g3", "escalated", "failed", "killed", "rejected")


@dataclass
class RunResult:
    variant: str
    spec: str
    repeat: int
    status: str = "error"
    rounds: int = 0
    cost_usd: float = 0.0
    tokens: int = 0
    seconds: float = 0.0
    tool_calls: dict[str, int] = field(default_factory=dict)
    note: str = ""


def variant_policy(base: str, drop: tuple[str, ...]) -> str:
    """policy.toml text with these tools removed from every agent's list (the [autonomy] keys stay)."""
    text = base
    for tool in drop:
        text = re.sub(rf'"{re.escape(tool)}",\s*', "", text)
    parsed = tomllib.loads(text)
    leaked = [(a, t) for a, p in parsed["agents"].items() for t in p.get("tools", []) if t in drop]
    if leaked:
        raise ValueError(f"could not remove {leaked} from the policy")
    return text


def environment(variant: str, home: Path, policy_file: Path, base: dict | None = None) -> dict:
    v = VARIANTS[variant]
    env = dict(base if base is not None else os.environ)
    env.update(WEAVE_HOME=str(home), WEAVE_KEYS=str(home / "keys"), WEAVE_POLICY=str(policy_file),
               WEAVE_RAG="1" if v["rag"] else "0")
    return env


def plan(specs: list[Path], variants: list[str], repeats: int) -> str:
    n = len(specs) * len(variants) * repeats
    return (f"{n} change runs = {len(specs)} spec(s) x {len(variants)} variant(s) x {repeats} repeat(s), backend "
            f"{config.BACKEND}. Each run goes through G1 and G2 with real model calls and stops at G3 (no merge); "
            f"spend per run is capped by the change's risk budget. Re-run with --run to start.")


def run(specs: list[Path], variants: list[str], repeats: int, out: Path, confirm: bool = False,
        timeout_s: int = 3600) -> list[RunResult]:
    if not confirm:
        raise PermissionError(plan(specs, variants, repeats))
    unknown = sorted(set(variants) - set(VARIANTS))
    if unknown:
        raise ValueError(f"unknown variants {unknown}; choose from {sorted(VARIANTS)}")
    out.mkdir(parents=True, exist_ok=True)
    base_policy = config.POLICY_FILE.read_text(encoding="utf-8")
    results = []
    for spec in specs:
        for r in range(repeats):
            for variant in variants:
                home = Path(tempfile.mkdtemp(prefix=f"weave-ablation-{variant}-"))
                policy_file = home / "policy.toml"
                policy_file.write_text(variant_policy(base_policy, VARIANTS[variant]["drop"]), encoding="utf-8")
                if (config.KNOWLEDGE / "knowledge.db").exists():  # the same approved design docs for every variant
                    shutil.copytree(config.KNOWLEDGE, home / "knowledge", ignore=shutil.ignore_patterns("models"))
                result_file = home / "result.json"
                cmd = [sys.executable, "-m", "weave", "rag-ablation-one", "--variant", variant, "--spec", str(spec),
                       "--repeat", str(r), "--out", str(result_file), "--timeout", str(timeout_s)]
                proc = subprocess.run(cmd, cwd=config.ROOT, env=environment(variant, home, policy_file),
                                      capture_output=True, text=True, timeout=timeout_s + 300, check=False)
                if result_file.exists():
                    res = RunResult(**json.loads(result_file.read_text(encoding="utf-8")))
                else:
                    res = RunResult(variant, spec.name, r, note=(proc.stderr or proc.stdout)[-500:])
                results.append(res)
                with (out / "results.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps(asdict(res)) + "\n")
    (out / "report.md").write_text(report(results), encoding="utf-8")
    return results


def run_one(variant: str, spec: Path, repeat: int, timeout_s: int) -> RunResult:
    """Inside the child process (its WEAVE_HOME is fresh): submit, approve G1 and G2, wait for a final state."""
    from .. import db, demo
    from ..cell import orchestrator
    demo.init(force=True)
    res, started = RunResult(variant, spec.name, repeat), time.time()

    def wait(cid: str) -> dict:
        end = time.time() + timeout_s
        while time.time() < end:
            ch = orchestrator.get(cid)
            if ch["status"] not in orchestrator.RUNNING and not orchestrator.is_active(cid):
                return ch
            time.sleep(1)
        raise TimeoutError(f"still {orchestrator.get(cid)['status']} after {timeout_s} s")

    cid = orchestrator.submit(spec.name, spec.read_bytes())
    try:
        ch = wait(cid)
        if ch["status"] == "await_g1":
            orchestrator.approve_g1(cid)
            ch = wait(cid)
        if ch["status"] == "await_g2":
            orchestrator.approve_g2(cid)
            ch = wait(cid)
        res.status, res.note = ch["status"], ch["note"][:300]
    except TimeoutError as e:
        res.status, res.note = "timeout", str(e)
        orchestrator.kill(cid)
    ch = orchestrator.get(cid)
    res.rounds, res.cost_usd, res.tokens = ch["round"], round(ch["spent"], 4), ch["tokens"]
    res.seconds = round(time.time() - started, 1)
    for row in db.rows("SELECT data FROM audit WHERE change_id=? AND kind='tool.call'", (cid,)):
        tool = json.loads(row["data"]).get("tool", "?")
        res.tool_calls[tool] = res.tool_calls.get(tool, 0) + 1
    return res


def report(results: list[RunResult]) -> str:
    """One row per variant: how often it reached G3, and what it cost to get there."""
    header = ("| Variant | Runs | Reached G3 | Escalated / failed | Mean rounds | Mean cost (USD) | Mean tokens | "
              "Mean minutes |")
    lines = [header, "|---|---|---|---|---|---|---|---|"]
    for variant in VARIANTS:
        rs = [r for r in results if r.variant == variant]
        if not rs:
            continue
        g3 = sum(r.status == "await_g3" for r in rs)
        bad = sum(r.status in ("escalated", "failed", "timeout", "error") for r in rs)
        lines.append(f"| {variant} | {len(rs)} | {g3}/{len(rs)} | {bad} | {statistics.mean(r.rounds for r in rs):.1f} | "
                     f"{statistics.mean(r.cost_usd for r in rs):.2f} | {statistics.mean(r.tokens for r in rs):.0f} | "
                     f"{statistics.mean(r.seconds for r in rs) / 60:.1f} |")
    lines.append("")
    lines.append("Small samples are noisy: one spec run once per variant shows direction, not significance. Use "
                 "several specs and --repeats 3 or more before deciding anything.")
    return "\n".join(lines)
