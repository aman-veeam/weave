"""Knowledge pages: design-doc upload, history, diff, revert, quarantine (the former AIfluence UI)."""
import difflib

from fastapi import File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from . import config
from .knowledge import docmodel, parse, service, store
from .web import _badge, _csrf, _error, _page, _post, _valid_commit, _valid_doc, _when, app, e, _mac

@app.get("/kb", response_class=HTMLResponse)
def kb_index():
    rows, broken = [], []
    for d in store.all_docs():
        if not store.verify_chain(d["id"]):
            broken.append(d["title"])
        h, cs = store.head(d["id"]), store.commits(d["id"])
        pending = sum(1 for c in cs if c["review"] == "needs_review")
        badges = (_badge("quarantined", "bad") if d["quarantined"] else "") + \
                 (_badge(f"{pending} awaiting review", "warn") if pending else "") + \
                 (_badge("history broken", "bad") if d["title"] in broken else "")
        latest = cs[0] if cs else None
        rows.append(
            f'<tr><td><a href="/kb/doc/{d["id"]}">{e(d["title"])}</a><br>{badges}</td>'
            f'<td>v{store.version_no(d["id"], latest["seq"]) if latest else 0}<br><span class="muted">{e(latest["author"])}, {_when(latest["ts"])}</span></td>'
            f'<td class="muted">{e(latest["message"])}<br>{e(latest["summary"][:200])}</td>'
            f'<td>{"<a class=btn href=/kb/doc/%s/commit/%s>Page view</a> <a class=btn href=/kb/doc/%s/summary>Summarize</a>" % (d["id"], h["hash"], d["id"]) if h else ""}</td></tr>')
    banner = (f'<div class="banner bad">History integrity check failed for: {e(", ".join(broken))}. '
              f"Someone changed the database or a stored file outside WEAVE.</div>") if broken else ""
    form = (f'<div class="card"><h3>Upload a design document</h3><form method="post" action="/kb/upload" enctype="multipart/form-data">'
            f'<input type="hidden" name="csrf" value="{_mac("csrf")}">'
            f'<p><label>Title (same title = new version of that document)<input type="text" name="title" maxlength="120" required></label></p>'
            f'<p><label>Commit message<input type="text" name="message" maxlength="300" required></label></p>'
            f'<p><input type="file" name="file" accept=".docx,.md,.pdf" required> <span class="muted">.docx, .md or .pdf (text PDFs, not scans), max {config.MAX_UPLOAD // 1048576} MB</span></p>'
            f'<button class="primary">Commit</button></form></div>')
    table = (f'<div class="card"><h3>Documents</h3><table><tr><th>Document</th><th>Latest</th><th>Last commit</th><th></th></tr>'
             f'{"".join(rows) or "<tr><td colspan=4 class=muted>Nothing yet. Upload the first design doc above.</td></tr>"}</table></div>')
    return _page("Documents", banner + form + table)


@app.post("/kb/upload")
async def upload(file: UploadFile = File(...), title: str = Form(...), message: str = Form(...), csrf: str = Form(...)):
    _csrf(csrf)
    data = await file.read(config.MAX_UPLOAD + 1)
    if len(data) > config.MAX_UPLOAD:
        return _error("File is too large", 413)
    try:
        doc_id, _, review = await run_in_threadpool(service.upload, title, message, file.filename or "", data)
    except (service.ActionError, parse.Rejected) as ex:
        return _error(str(ex))
    return RedirectResponse(f"/kb/doc/{doc_id}", 303)


@app.get("/kb/doc/{doc_id}", response_class=HTMLResponse)
def doc_page(doc_id: str):
    d = _valid_doc(doc_id)
    cs, h = store.commits(doc_id), store.head(doc_id)
    banner = ""
    if not store.verify_chain(doc_id):
        banner += '<div class="banner bad">History integrity check FAILED. Treat this document as untrusted.</div>'
    if d["quarantined"]:
        banner += f'<div class="banner bad">Quarantined: hidden from agent search. Reason: {e(d["quarantine_reason"])}</div>'
    actions = f'<a class="btn" href="/kb/doc/{doc_id}/summary">Summarize design</a> ' if h else ""
    if h and store.prev_approved(doc_id, h["seq"]):
        actions += _post(f"/kb/doc/{doc_id}/revert-last", "Revert last commit", "danger") + " "
    actions += _post(f"/kb/doc/{doc_id}/release", "Release from quarantine") if d["quarantined"] else \
        _post(f"/kb/doc/{doc_id}/quarantine", "Quarantine", "danger", '<input type="text" name="reason" placeholder="Why? (optional)" maxlength="200" style="width:220px"> ')
    rows = []
    for c in cs:
        n = store.version_no(doc_id, c["seq"])
        st = c["stats"]
        stats = f'+{len(st["added"])} ~{len(st["changed"])} -{len(st["removed"])}' if c["kind"] == "upload" or st.get("old_count") else ""
        flags = "".join(_badge(f, "warn") for f in c["flags"])
        rcls = {"approved": "ok", "needs_review": "warn", "rejected": "bad"}[c["review"]]
        btns = f'<a class="btn" href="/kb/doc/{doc_id}/commit/{c["hash"]}">Page view</a> <a class="btn" href="/kb/doc/{doc_id}/diff/{c["hash"]}">Diff</a> <a class="btn" href="/kb/doc/{doc_id}/summary/{c["hash"]}">Summary</a> '
        if c["review"] == "approved" and (not h or c["hash"] != h["hash"]):
            btns += _post(f"/kb/doc/{doc_id}/restore/{c['hash']}", "Restore")
        if c["review"] == "needs_review":
            btns += _post(f"/kb/doc/{doc_id}/approve/{c['hash']}", "Approve", "primary") + " " + _post(f"/kb/doc/{doc_id}/reject/{c['hash']}", "Reject", "danger")
        is_head = " " + _badge("live", "ok") if h and c["hash"] == h["hash"] else ""
        rows.append(f'<tr><td>v{n}<br><span class="muted">{c["hash"][:8]}</span></td>'
                    f'<td>{e(c["message"])}{is_head}<br>{flags}<br><span class="muted">{e(c["summary"])}</span></td>'
                    f'<td>{e(c["author"])}<br><span class="muted">{_when(c["ts"])}</span><br>{_badge(c["review"].replace("_", " "), rcls)}'
                    f'{_badge(c["kind"])} <span class="muted">{stats}</span></td><td>{btns}</td></tr>')
    return _page(d["title"], f'<h2>{e(d["title"])}</h2>{banner}<p>{actions}</p><div class="card"><h3>Commit history</h3>'
                 f'<table><tr><th>Ver</th><th>Commit</th><th>Who / when</th><th></th></tr>{"".join(rows)}</table></div>')


def _render(blocks) -> str:
    out, in_list, in_table = [], False, False
    for b in blocks:
        if b["t"] != "li" and in_list:
            out.append("</ul>")
            in_list = False
        if b["t"] != "row" and in_table:
            out.append("</table>")
            in_table = False
        if b["t"] == "row":
            tag = "td" if in_table else "th"  # first row of a table is its header
            if not in_table:
                out.append('<table class="grid">')
                in_table = True
            out.append("<tr>" + "".join(f"<{tag}>{e(c)}</{tag}>" for c in (b.get("cells") or [b["x"]])) + "</tr>")
        elif b["t"] == "li":
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{e(b['x'])}</li>")
        elif b["t"].startswith("h"):
            lvl = int(b["t"][1]) + 1
            out.append(f"<h{lvl}>{e(b['x'])}</h{lvl}>")
        elif b["t"] == "code":
            out.append(f"<pre>{e(b['x'])}</pre>")
        else:
            out.append(f"<p>{e(b['x'])}</p>")
    if in_list:
        out.append("</ul>")
    if in_table:
        out.append("</table>")
    return "".join(out)


@app.get("/kb/doc/{doc_id}/commit/{h}", response_class=HTMLResponse)
def commit_page(doc_id: str, h: str):
    d, c = _valid_doc(doc_id), _valid_commit(doc_id, h)
    live = store.head(doc_id)
    note = ""
    if c["review"] != "approved":
        note = f'<div class="banner warn">This version is {e(c["review"].replace("_", " "))} and is NOT visible to agents.</div>'
    elif live and live["hash"] != c["hash"]:
        note = '<div class="banner warn">Older version. Agents currently see a newer one.</div>'
    meta = f'<p class="muted">v{store.version_no(doc_id, c["seq"])} &middot; {e(c["author"])} &middot; {_when(c["ts"])} &middot; {e(c["message"])}</p>'
    return _page(d["title"], f'<h2>{e(d["title"])}</h2>{meta}{note}'
                 f'<div class="card">{_render(c["model"]["blocks"])}</div><a class="btn" href="/kb/doc/{doc_id}/summary/{h}">Summarize this version</a> '
                 f'<a class="btn" href="/kb/doc/{doc_id}">Back to history</a>')


@app.get("/kb/doc/{doc_id}/diff/{h}", response_class=HTMLResponse)
def diff_page(doc_id: str, h: str):
    d, c = _valid_doc(doc_id), _valid_commit(doc_id, h)
    prev = store.prev_commit(doc_id, c["seq"])
    new = {(s["title"]): s["text"] for s in docmodel.sections(c["model"]["blocks"])}
    old = {(s["title"]): s["text"] for s in docmodel.sections(prev["model"]["blocks"])} if prev else {}
    parts = []
    for title in list(dict.fromkeys([*old, *new])):
        a, b = old.get(title), new.get(title)
        if a == b:
            continue
        lines = difflib.unified_diff((a or "").splitlines(), (b or "").splitlines(), lineterm="", n=1)
        body = "".join(
            f'<div class="{"add" if l.startswith("+") else "del" if l.startswith("-") else ""}"><pre>{e(l)}</pre></div>'
            for l in lines if not l.startswith(("+++", "---", "@@")))
        tag = "added" if a is None else "removed" if b is None else "changed"
        parts.append(f'<div class="card"><h4>{e(title)} {_badge(tag)}</h4><div class="diff">{body}</div></div>')
    head = "Initial version" if not prev else f"Changes since v{store.version_no(doc_id, prev['seq'])}"
    return _page("Diff", f'<h2>{e(d["title"])}: {head}</h2>{"".join(parts) or "<p class=muted>No text changes.</p>"}'
                 f'<a class="btn" href="/kb/doc/{doc_id}">Back to history</a>')


@app.get("/kb/doc/{doc_id}/summary", response_class=HTMLResponse)
@app.get("/kb/doc/{doc_id}/summary/{h}", response_class=HTMLResponse)
def summary_page(doc_id: str, h: str | None = None):
    d = _valid_doc(doc_id)
    c = _valid_commit(doc_id, h) if h else store.head(doc_id)
    if not c:
        return _error("This document has no approved version to summarize yet", 404)
    secs = docmodel.sections(c["model"]["blocks"])
    s = docmodel.design_summary(secs)
    n = store.version_no(doc_id, c["seq"])
    pts = "".join(
        f"<h4>{e(label)}</h4><ul>" + "".join(f"<li>{e(sent)} <span class=muted>({e(sec)})</span></li>" for sec, sent in items) + "</ul>"
        for label, items in s["points"].items()) or "<p class=muted>No decisions, risks or requirements were detected by keyword. Read the outline below.</p>"
    outline = "".join(f"<tr><td>{e(t)}</td><td class=muted>{e(first)}</td></tr>" for t, first in s["outline"])
    changes = "".join(f'<li>v{store.version_no(doc_id, x["seq"])}: {e(x["message"])} <span class=muted>({e(x["author"])}, {_when(x["ts"])})</span></li>'
                      for x in store.commits(doc_id)[:6])
    note = ""
    if c["review"] != "approved":
        note = f'<div class="banner warn">This version is {e(c["review"].replace("_", " "))} and is NOT visible to agents.</div>'
    body = (f'<h2>{e(d["title"])}: design summary</h2><p class="muted">v{n} &middot; {e(c["author"])} &middot; {_when(c["ts"])} &middot; '
            f'{len(secs)} sections &middot; {s["words"]} words</p>{note}'
            f'<div class="banner warn">Made on this computer by picking sentences out of the document. No AI was used and nothing was sent anywhere. '
            f"It can miss things, so check important facts in the page view.</div>"
            f'<div class="card"><h3>Key points</h3>{pts}</div>'
            f'<div class="card"><h3>Outline</h3><table><tr><th>Section</th><th>Opens with</th></tr>{outline}</table></div>'
            f'<div class="card"><h3>Recent commits</h3><ul>{changes}</ul></div>'
            f'<a class="btn" href="/kb/doc/{doc_id}/commit/{c["hash"]}">Page view</a> <a class="btn" href="/kb/doc/{doc_id}">Back to history</a>')
    return _page(f'{d["title"]} summary', body)


def _act(doc_id: str, csrf: str, fn, *args):
    _csrf(csrf)
    _valid_doc(doc_id)
    try:
        fn(*args)
    except (service.ActionError, parse.Rejected) as ex:
        return _error(str(ex))
    return RedirectResponse(f"/kb/doc/{doc_id}", 303)


@app.post("/kb/doc/{doc_id}/revert-last")
def revert_last(doc_id: str, csrf: str = Form(...)):
    return _act(doc_id, csrf, service.revert_last, doc_id)


@app.post("/kb/doc/{doc_id}/restore/{h}")
def restore(doc_id: str, h: str, csrf: str = Form(...)):
    _valid_commit(doc_id, h)
    return _act(doc_id, csrf, service.restore, doc_id, h)


@app.post("/kb/doc/{doc_id}/approve/{h}")
def approve(doc_id: str, h: str, csrf: str = Form(...)):
    _valid_commit(doc_id, h)
    return _act(doc_id, csrf, service.review, doc_id, h, True)


@app.post("/kb/doc/{doc_id}/reject/{h}")
def reject(doc_id: str, h: str, csrf: str = Form(...)):
    _valid_commit(doc_id, h)
    return _act(doc_id, csrf, service.review, doc_id, h, False)


@app.post("/kb/doc/{doc_id}/quarantine")
def quarantine(doc_id: str, csrf: str = Form(...), reason: str = Form("")):
    return _act(doc_id, csrf, service.quarantine, doc_id, True, reason)


@app.post("/kb/doc/{doc_id}/release")
def release(doc_id: str, csrf: str = Form(...)):
    return _act(doc_id, csrf, service.quarantine, doc_id, False)


