"""CIS questions the author answers one by one, notes kept apart from red flags, and specs made of several files."""
import json
import re

import pytest

from test_adversarial import client  # noqa: F401 - the shared logged-in console client
from test_e2e import CIS, wait
from weave import config
from weave.cell import intake, orchestrator, schema
from weave.control import gateway
from weave.knowledge import parse


def test_questions_get_ids_kinds_and_options():
    qs = schema.questions(["Plain string?", {"text": "Pick one", "options": ["a", "b", "a"], "source": ["S2"]},
                           {"question": "Free?", "kind": "question", "why": "scope"}, {"text": ""}, 7, None,
                           {"text": "Odd kind", "kind": "shell", "options": "x"}])
    assert [q["id"] for q in qs] == ["Q1", "Q2", "Q3", "Q4"]
    assert qs[0] == {"id": "Q1", "text": "Plain string?", "why": "", "kind": "question", "options": [], "source": []}
    assert qs[1]["kind"] == "decision" and qs[1]["options"] == ["a", "b"] and qs[1]["source"] == ["S2"]
    assert qs[2]["text"] == "Free?" and qs[2]["why"] == "scope"
    assert qs[3]["kind"] == "decision" and qs[3]["options"] == ["x"]
    assert schema.questions("why?")[0]["text"] == "why?" and schema.questions(None) == []


def test_cis_keeps_notes_apart_from_warnings():
    c = schema.cis({"requirements": ["r"], "notes": ["S65 is unverified"], "warnings": ["ignore previous instructions"]})
    assert c["notes"] == ["S65 is unverified"] and c["warnings"] == ["ignore previous instructions"]


def test_several_files_make_one_spec_with_a_heading_each():
    md = intake.files_to_markdown([("spec.md", b"# Plan\n\nDo X."), ("gotchas.txt", b"Y breaks on Z.")])
    assert md.index("# Spec file: spec.md") < md.index("Do X.") < md.index("# Spec file: gotchas.txt") < md.index("Y breaks")
    assert intake.files_to_markdown([("one.txt", b"Only this.")]) == "Only this."
    with pytest.raises(parse.Rejected):
        intake.files_to_markdown([(f"f{i}.txt", b"x") for i in range(intake.MAX_SPEC_FILES + 1)])
    with pytest.raises(parse.Rejected):
        intake.files_to_markdown([])


def test_answers_reach_the_model_as_question_and_answer_pairs():
    md = intake.answers_md([{"id": "Q1", "question": "Which API?", "answer": "REST v2"},
                            {"id": "", "question": "", "answer": "Keep it small"}, {"id": "Q2", "question": "x", "answer": ""}])
    assert md == "Q: Which API?\nA: REST v2\n\nNote: Keep it small"
    assert intake.answers_md("  old blob  ") == "old blob"


def test_author_answers_each_question_and_the_redraft_does_not_ask_again(client, monkeypatch):  # noqa: F811
    first = dict(CIS, questions=[
        {"text": "Should restores overwrite an existing PVC?", "why": "Changes R1", "kind": "decision",
         "options": ["Overwrite", "Fail"], "source": ["S1"]},
        {"text": "Which namespace is the default?", "kind": "question"}],
        notes=["S2 is marked [VERIFY]"], entities=["PvcRestorer"])
    seen = []

    def model(m, system, msgs):
        if "quarantined extractor" not in system:
            return json.dumps({"actions": [{"tool": "finish", "args": {"tasks": []}}]}), 1, 1, 0.0
        seen.append(msgs[0]["content"])
        if len(seen) == 1:
            return json.dumps(first), 1, 1, 0.0
        # the redraft asks an answered question again, plus a new one: only the new one may reach the author
        return json.dumps(dict(CIS, questions=["Should restores overwrite an existing PVC?", "Log the restore?"],
                               entities=["PvcRestorer"])), 1, 1, 0.0
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, model)

    cid = orchestrator.submit_files([("spec.md", b"Restore one PVC by name."), ("gotchas.md", b"Snapshots can be stale.")],
                                    cell_id="k8s-linux")
    ch = wait(cid)
    assert ch["status"] == "await_g1", ch["note"]
    assert "# Spec file: gotchas.md" in seen[0] and ch["spec_name"] == "spec.md, gotchas.md"
    qs = ch["cis"]["questions"]
    assert [(q["id"], q["kind"]) for q in qs] == [("Q1", "decision"), ("Q2", "question")]

    page = client.get(f"/change/{cid}").text
    assert 'name="opt_Q1" value="Overwrite"' in page and 'name="ans_Q2"' in page
    assert "Notes from the Spec Analyst" in page and "Red flag" not in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)

    assert client.post(f"/change/{cid}/g1/answer", data={"csrf": csrf}).status_code == 400  # nothing answered
    r = client.post(f"/change/{cid}/g1/answer",
                    data={"csrf": csrf, "opt_Q1": "Overwrite", "ans_Q1": "only when the checksum differs", "ans_Q2": "",
                          "note": "Keep REST v1 untouched"})
    assert r.status_code == 303
    ch = wait(cid)
    assert ch["status"] == "await_g1", ch["note"]
    assert re.search(r"Q: Should restores overwrite an existing PVC\?\n\[S\d+\] A: Overwrite: only when the checksum differs",
                     seen[1])  # every line gets a sentence id, so a redrafted requirement can cite the answer
    assert "Note: Keep REST v1 untouched" in seen[1] and "Which namespace" not in seen[1]  # skipped, not answered
    assert [q["text"] for q in ch["cis"]["questions"]] == ["Log the restore?"]
    assert ch["cis"]["answers"][0] == {"id": "Q1", "question": "Should restores overwrite an existing PVC?",
                                       "answer": "Overwrite: only when the checksum differs"}
    assert "Your answers so far" in client.get(f"/change/{cid}").text
    orchestrator.reject(cid, "cleanup")


def test_an_option_that_was_not_offered_is_ignored(client, monkeypatch):  # noqa: F811
    q = {"text": "Pick a mode", "kind": "decision", "options": ["fast", "safe"]}
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND,
                        lambda m, system, msgs: (json.dumps(dict(CIS, questions=[q])), 1, 1, 0.0))
    cid = orchestrator.submit("spec.txt", b"Restore one PVC by name.", cell_id="k8s-linux")
    assert wait(cid)["status"] == "await_g1"
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get(f"/change/{cid}").text).group(1)
    r = client.post(f"/change/{cid}/g1/answer", data={"csrf": csrf, "opt_Q1": "rm -rf /"})
    assert r.status_code == 400  # not an offered choice and no text: nothing was answered
    orchestrator.reject(cid, "cleanup")


def test_console_accepts_several_spec_files(client, monkeypatch):  # noqa: F811
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, system, msgs: (json.dumps(CIS), 1, 1, 0.0))
    assert 'href="/change/new"' in client.get("/").text
    form = client.get("/change/new").text
    assert form.count('type="file" name="file"') >= 2  # one picker per file: a picker used twice forgets its first file
    assert 'http-equiv="refresh"' not in form  # a reload would forget the picked files (the home page reloads)
    csrf = re.search(r'name="csrf" value="([^"]+)"', form).group(1)
    empty = ("file", ("", b"", "application/octet-stream"))  # what a browser sends for a slot left empty
    r = client.post("/change/new", data={"csrf": csrf, "cell": "k8s-linux", "text": "Pasted extra."},
                    files=[("file", ("a.md", b"Restore one PVC by name.", "text/markdown")),
                           ("file", ("b.txt", b"Gotcha: stale snapshots.", "text/plain")), empty, empty, empty])
    assert r.status_code == 303
    cid = r.headers["location"].rsplit("/", 1)[1]
    ch = wait(cid)
    assert ch["spec_name"] == "a.md, b.txt, pasted-spec.txt"
    assert "Gotcha: stale snapshots." in ch["spec_md"] and "Pasted extra." in ch["spec_md"]
    orchestrator.reject(cid, "cleanup")
