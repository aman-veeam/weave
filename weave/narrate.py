"""Turns audit and CDC events into plain-English sentences for people. The raw record stays one click away."""
import json

AGENTS = {"spec_analyst": "Spec Analyst", "planner": "Planner", "development": "Development agent",
          "test": "Test agent", "review": "Code Review agent", "validator": "Requirements Validator", "security": "Security Audit agent",
          "broadcast": "Broadcast agent", "orchestrator": "Orchestrator", "gateway": "AI gateway",
          "knowledge_ingestor": "Knowledge ingestor", "admin": "Admin", "github": "GitHub"}
GATES = {"G1": "signed the Change Intent Spec (G1)", "G1+G2": "signed the CIS and approved the plan (G1+G2)",
         "G2": "reviewed the plan (G2)", "G3": "reviewed the pull request (G3, on GitHub for cells with a url)",
         "ESCALATION": "the escalated change and merged it, overriding what the agents left open"}
VERDICT = {"approved": "approved", "rejected": "rejected", "revise": "answered the open questions",
           "changes_requested": "requested changes"}
TOOL_VERB = {"read_file": "read", "list_files": "listed files in", "search_code": "searched the code for",
             "find_symbol": "looked up", "callers_of": "looked up callers of", "search_designs": "searched design docs for",
             "read_decisions": "read the decision log", "propose_decision": "proposed a decision on",
             "write_file": "wrote", "replace_in_file": "edited", "run_tests": "ran the tests"}
RULES = {"autonomy.ceiling": "its autonomy level is too low for this", "tool.allowlist": "that tool is not on its allow-list",
         "scope.write": "the file is outside its write scope", "scope.deny": "the file is on the deny list",
         "scope.escape": "the path would leave the repository", "data.restricted": "the file is security-restricted",
         "supply_chain.dependency": "dependency changes need a security review", "kill.switch": "the kill switch is on",
         "lease.conflict": "another agent is editing that file", "tool.unknown": "the tool is unknown",
         "opa.unavailable": "the policy engine (OPA) did not answer, so everything is denied"}
STATUS = {"intake": "the Spec Analyst is reading the spec", "await_g1": "waiting for a human to sign the spec (G1)",
          "planning": "the Planner is drafting the plan", "await_g2": "waiting for a human to approve the plan (G2)",
          "building": "Development and Test are working", "checking": "deterministic checks are running",
          "reviewing": "Code Review, the Validator and Security Audit are reviewing", "await_g3": "waiting for a human to approve the PR (G3)",
          "escalated": "stopped, waiting for a human", "merged": "merged", "approved": "approved", "pr_open": "pull request open on GitHub",
          "rejected": "rejected", "failed": "failed", "killed": "killed"}
CATEGORIES = [("", "Everything"), ("human", "Human decisions"), ("agent", "Agent actions"), ("blocked", "Blocked"),
              ("model", "Model calls"), ("knowledge", "Knowledge"), ("system", "System")]


def who(actor: str) -> str:
    return AGENTS.get(actor, actor)


def is_human(actor: str, kind: str) -> bool:
    return actor not in AGENTS and actor not in ("tester", "t", "test") or kind.startswith(("gate.", "admin.", "kb."))


def describe(kind: str, actor: str, d: dict) -> dict:
    """{category, actor, text, tone} for one event. tone: ok | warn | bad | '' (neutral)."""
    a = who(actor)
    human = is_human(actor, kind)

    def out(cat, text, tone=""):
        return {"category": "human" if human and cat != "blocked" else cat, "actor": a, "text": text, "tone": tone,
                "human": human}

    if kind.startswith("gate."):
        g = kind[5:]
        v = d.get("verdict", "")
        tail = f": “{d['comment'][:160]}”" if d.get("comment") else ""
        tone = "ok" if v == "approved" else "bad" if v == "rejected" else "warn"
        return out("human", f"{a} {VERDICT.get(v, v)} — {GATES.get(g, g)}{tail}", tone)
    if kind == "change.submitted":
        return out("human", f"{a} submitted a new spec ({d.get('spec', '')})")
    if kind == "change.status":
        return out("system", f"Now {STATUS.get(d.get('status', ''), d.get('status', ''))}. {d.get('note', '')}".strip(),
                   "bad" if d.get("status") in ("escalated", "failed", "killed") else "ok" if d.get("status") in ("merged", "pr_open") else "")
    if kind == "cis.drafted":
        return out("agent", f"Spec Analyst drafted the CIS: {d.get('requirements')} requirements, risk {d.get('risk')}, "
                            f"autonomy ceiling L{d.get('ceiling')}" + (f", {len(d['warnings'])} warning(s)" if d.get("warnings") else ""),
                   "warn" if d.get("warnings") else "")
    if kind == "intent.qualified":
        how = {"human": "the author chose it", "single-cell": "it is the only cell", "name-match": "its name matches the spec",
               "profile": "best match to the cell profiles", "history+profile": "best match to the cell profiles and past changes"}
        scores = d.get("scores") or {}
        top = sorted(scores, key=lambda c: scores[c].get("total", 0), reverse=True)[:2]
        ranked = ", ".join(f"{c} {scores[c].get('total', 0):.2f}" for c in top)
        if not d.get("cell"):
            return out("agent", "Spec Analyst could not tell which cell this spec belongs to: the best matches are too "
                                f"close to call ({ranked}; gap {float(d.get('margin') or 0):.3f}). A human picks the cell", "warn")
        risk = f" Early risk hint: {d['risk_hint']} ({'; '.join(d.get('risk_hint_why', []))})." if d.get("risk_hint") else ""
        sure = f", {float(d['confidence']):.0%} sure" if d.get("confidence") is not None else ""
        return out("agent", f"Spec Analyst routed this spec to the {d['cell']} cell ({how.get(d.get('method'), d.get('method'))}"
                            f"{sure}).{risk}", "warn" if d.get("risk_hint") == "high" else "")
    if kind == "agent.spawn":
        return out("agent", f"Orchestrator started the {who(d.get('agent', ''))} on task {d.get('task')} "
                            f"(model {d.get('model', d.get('tier'))}, autonomy L{d.get('level')})")
    if kind == "agent.finish":
        return out("agent", f"{a} finished task {d.get('task')} after {d.get('steps')} step(s)", "ok")
    if kind == "tool.call":
        t, args = d.get("tool", ""), d.get("args", {})
        target = args.get("path") or args.get("pattern") or args.get("name") or args.get("node_id") or args.get("query") or ""
        if t == "list_files" and not str(target).strip():
            target = "the repository root"
        if t == "propose_decision":
            target = ", ".join(args.get("scope", [])) if isinstance(args.get("scope"), list) else str(args.get("scope", ""))
        return out("agent", f"{a} {TOOL_VERB.get(t, t)} {target}".rstrip(), "ok" if t in ("write_file", "replace_in_file") else "")
    if kind == "policy.deny":
        t, args = d.get("tool", ""), d.get("args", {})
        target = args.get("path") or ("the repository root" if t == "list_files" else "")
        return out("blocked", f"Policy blocked the {a} from {TOOL_VERB.get(t, t)} {target}".rstrip()
                              + f": {RULES.get(d.get('rule'), d.get('rule'))}. ({d.get('reason', '')})", "bad")
    if kind == "model.call":
        g = d.get("guardrails") or {}
        notes = []
        if g.get("input_secrets_redacted"):
            notes.append("secrets redacted before sending: " + ", ".join(g["input_secrets_redacted"]))
        if g.get("output_secrets_redacted"):
            notes.append("secrets removed from the reply")
        if g.get("input_injection_patterns"):
            notes.append(f"{g['input_injection_patterns']} injection pattern(s) flagged")
        return out("model", f"{a} called {d.get('model')} — {int(d.get('tokens_in', 0)) + int(d.get('tokens_out', 0)):,} "
                            f"tokens, ${float(d.get('cost', 0)):.4f}" + (". Guardrails: " + "; ".join(notes) if notes else ""),
                   "warn" if notes else "")
    if kind == "guardrail.schema_retry":
        return out("model", f"Output guardrail rejected a reply from the {who(d.get('agent', ''))} ({d.get('error')}); "
                            f"asked again (attempt {d.get('attempt')})", "warn")
    if kind.startswith("decision."):
        st = kind.split(".", 1)[1]
        verb = {"committed": "committed", "rejected": "rejected (conflict)", "superseded": "superseded"}.get(st, st)
        return out("agent", f"Decision #{d.get('seq')} by the {who(d.get('author', ''))} {verb}: [{d.get('type')}] "
                            f"{', '.join(d.get('scope', []))} — {str(d.get('text', ''))[:160]}",
                   "bad" if st == "rejected" else "")
    if kind == "broadcast.notify":
        return out("agent", f"Broadcast agent told the {who(d.get('agent', ''))} about a change it depends on ({d.get('topic')})")
    if kind == "broadcast.ack":
        return out("agent", f"Agent run {d.get('run')} acknowledged {d.get('notices')} context refresh(es)", "ok")
    if kind == "kg.node.changed":
        return out("knowledge", f"Code graph {d.get('cell')} updated: {len(d.get('added', []))} added, "
                                f"{len(d.get('modified', []))} changed, {len(d.get('removed', []))} removed "
                                f"({', '.join(d.get('files', [])[:4])})")
    if kind == "kg.build_failed":
        return out("knowledge", f"Code graph rebuild for {d.get('cell')} failed: {d.get('error')}", "bad")
    if kind == "workspace.created":
        return out("system", f"Created an isolated git worktree on branch {d.get('branch')}")
    if kind == "workspace.commit":
        return out("system", f"Committed round {int(d.get('round', 0)) + 1} of agent work" + (f" ({str(d.get('sha'))[:10]})" if d.get("sha") else " (no changes)"))
    if kind == "checks.run":
        failed = d.get("failed") or []
        return out("system", "Deterministic checks passed" if d.get("passed") else f"Deterministic checks failed: {', '.join(failed)}",
                   "ok" if d.get("passed") else "bad")
    if kind == "review.done":
        rb, vb, sb = d.get("review_blocking", 0), d.get("validator_blocking", 0), d.get("security_blocking", 0)
        clean = not rb and not vb and not sb
        return out("agent", "Code Review, Validator and Security Audit found nothing blocking" if clean else
                   f"Reviewers found {rb} blocking review finding(s), {vb} validator block(s) and {sb} security finding(s)",
                   "ok" if clean else "bad")
    if kind == "change.merged":
        return out("human", f"{a} merged the change into {d.get('into')} ({str(d.get('sha'))[:10]})"
                   + (f" on GitHub (PR #{d.get('pr')})" if d.get("via") == "github" else ""), "ok")
    if kind == "change.pr_opened":
        return out("system", f"{'Found the open' if d.get('reused') else 'Opened a'} GitHub pull request #{d.get('number')} "
                             f"({d.get('url')}). Approval and merge happen on GitHub", "ok")
    if kind == "change.pr_updated":
        return out("system", f"Pushed the new round to GitHub pull request #{d.get('number')}; it updates in place", "ok")
    if kind == "change.pr_changes_requested":
        return out("human", f"{a} requested changes on GitHub pull request #{d.get('pr')}"
                   + ("; the round limit is reached, a human has to decide" if d.get("escalated") else ": a new round starts"), "warn")
    if kind == "change.pr_conflict":
        return out("system", f"Pull request #{d.get('pr')} conflicts with {d.get('base')}: resolve it on GitHub or request changes", "warn")
    if kind == "change.pr_stale":
        return out("system", f"Pull request #{d.get('pr')} has had no activity for {d.get('days')} days", "warn")
    if kind == "change.pr_failed":
        return out("system", f"The branch could not be pushed or the GitHub pull request could not be opened: {d.get('error')}", "bad")
    if kind == "change.pr_closed":
        return out("system", f"Pull request #{d.get('pr')} was closed on GitHub without merging", "bad")
    if kind == "change.pr_poll_failed":
        return out("system", f"Could not ask GitHub about the pull request: {d.get('error')}", "warn")
    if kind == "change.merge_failed":
        return out("human", f"Merge into {d.get('into')} failed and was rolled back; the checkout is unchanged", "bad")
    if kind.startswith("admin."):
        what = {"admin.pause": "paused the change", "admin.resume": "resumed the change", "admin.kill": "killed the change",
                "admin.retry": f"retried the change ({d.get('from_status')} → {d.get('to')})",
                "admin.kill_all": "turned the GLOBAL kill switch " + ("ON" if d.get("on") else "off"),
                "admin.replay": f"replayed model call {d.get('trace')} of the {who(d.get('agent', ''))} on the {d.get('tier')} tier"}.get(kind, kind)
        return out("human", f"{a} {what}", "bad" if "kill" in kind else "warn")
    if kind.startswith("kb."):
        return out("human", f"{a} {kind[3:]} design doc {d.get('doc') or d.get('title', '')}")
    if kind == "registry.changed":
        return out("system", "Agent registry changed: " + (", ".join(
            [f"{n} updated" for n in d.get("changed", {})] + [f"{n} added" for n in d.get("added", [])] +
            [f"{n} removed" for n in d.get("removed", [])]) or "no cards"), "warn")
    if kind == "maintenance.prune":
        return out("system", f"Retention cleanup removed {d.get('events', 0)} events and {d.get('traces', 0)} traces")
    if kind == "error":
        return out("system", f"Internal error: {d.get('error')}", "bad")
    if kind == "rag.retrieve":
        hits = d.get("hits") or []
        q = str(d.get("query", ""))[:120]
        if not hits:
            return out("agent", f"{a} searched the design docs for “{q}” and found nothing relevant", "warn")
        top = "; ".join(str(h.get("section")) if str(h.get("section")).startswith(str(h.get("title")))
                        else f"{h.get('title')} > {h.get('section')}" for h in hits[:3])
        return out("agent", f"{a} retrieved {len(hits)} design-doc section(s) for “{q}”: {top}", "ok")
    return out("system", f"{a}: {kind} {json.dumps(d, ensure_ascii=False)[:200]}")
