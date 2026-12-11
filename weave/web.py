"""WEAVE admin console. Local browser UI. Server-rendered, no JavaScript. Bound to 127.0.0.1
unless WEAVE_BIND says otherwise (in a container); the Host allowlist applies either way.

Defences: Host allowlist (DNS rebinding), entry token + strict cookie, CSRF token + Origin check on every POST,
strict CSP, every value HTML-escaped, uploads size-capped and parsed without ever executing anything.
"""
import hashlib
import hmac
import html
import os
import re
import secrets
import time
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from . import config
from .knowledge import store

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
SECRET = secrets.token_bytes(32)
ENTRY = secrets.token_urlsafe(24)
# Browsers keep cookies per host name, not per port: two WEAVE consoles on localhost:18765 and localhost:18766 (two
# tenants' port-forwards) would overwrite each other's session cookie. A name unique to this process keeps them apart;
# sessions end with the process anyway, because SECRET does.
COOKIE = "weave_" + secrets.token_hex(4)
_entry_used = False  # the login link works once: it ends up in browser history and terminal scrollback
ALLOWED_HOSTS: set[str] = set()
# Loopback names on any port: DNS rebinding needs a hostname the attacker controls, and these cannot be rebound. Lets
# `kubectl port-forward` (or a published container port) use whatever local port is free.
LOOPBACK = re.compile(r"^(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?$")
SLUG = re.compile(r"^[a-z0-9-]{1,80}$")
e = html.escape

CSS = """
:root{--bg:#f3f5fa;--card:#fff;--ink:#141a2a;--muted:#66708a;--line:#e4e8f1;--brand:#4338ca;--brand2:#6d28d9;
--ok:#0f9d58;--okbg:#e3f6ea;--warn:#b26a00;--warnbg:#fff3d6;--bad:#c62828;--badbg:#fde7e7;--info:#1d4ed8;--infobg:#e6eeff;
--human:#7c3aed;--humanbg:#f1e9ff}
*{box-sizing:border-box}body{font:15px/1.55 "Segoe UI",system-ui,-apple-system,sans-serif;margin:0;background:var(--bg);color:var(--ink)}
a{color:var(--brand)}a:hover{color:var(--brand2)}
header{background:linear-gradient(100deg,#0f172a,#1e1b4b 60%,#312e81);color:#fff;padding:0 28px;display:flex;align-items:center;
gap:28px;min-height:58px;flex-wrap:wrap;box-shadow:0 2px 10px rgba(15,23,42,.25)}
header .brand{color:#fff;text-decoration:none;font-weight:800;font-size:20px;letter-spacing:.12em}
header .brand small{display:block;font-size:10px;font-weight:500;letter-spacing:.06em;opacity:.7}
header nav{display:flex;gap:4px;flex-wrap:wrap;flex:1}header nav a{color:#dbe1ff;text-decoration:none;padding:7px 12px;border-radius:8px;font-size:14px}
header nav a:hover{background:rgba(255,255,255,.12);color:#fff}
header .who{color:#dbe1ff;font-size:13px;white-space:nowrap}header .who b{color:#fff}
header .you{background:var(--human);color:#fff;padding:7px 14px;border-radius:999px;font-weight:600;font-size:13px;text-decoration:none}
header .you.none{background:rgba(255,255,255,.14);font-weight:400}
main{max-width:1240px;margin:0 auto;padding:24px 28px 60px}h2{margin:4px 0 6px;font-size:24px}h3{margin:0 0 12px;font-size:17px}h4{margin:18px 0 8px;font-size:14px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin-bottom:18px;box-shadow:0 1px 3px rgba(20,26,42,.05)}
.card.you{border:2px solid var(--human);background:linear-gradient(180deg,#faf7ff,#fff)}
.card.you h3:before{content:"YOUR DECISION";display:inline-block;background:var(--human);color:#fff;font-size:11px;letter-spacing:.08em;padding:2px 8px;border-radius:999px;margin-right:10px;vertical-align:2px}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:18px}@media(max-width:900px){.cols{grid-template-columns:1fr}}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px;margin-bottom:18px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px}.stat b{display:block;font-size:26px}.stat span{color:var(--muted);font-size:13px}
table{width:100%;border-collapse:collapse}th{font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:600}
td,th{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}tr:last-child td{border-bottom:0}
.kv td:first-child{color:var(--muted);width:190px}.small{font-size:13px}.muted{color:var(--muted);font-size:13px}
.badge{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600;background:#eef1f7;color:#3b4560;margin:1px 4px 1px 0;white-space:nowrap}
.badge.ok,.ok{background:var(--okbg);color:var(--ok)}.badge.warn,.warn{background:var(--warnbg);color:var(--warn)}
.badge.bad,.bad{background:var(--badbg);color:var(--bad)}.badge.info{background:var(--infobg);color:var(--info)}.badge.human{background:var(--humanbg);color:var(--human)}
.banner{padding:12px 16px;border-radius:12px;margin-bottom:16px;border:1px solid transparent}
.banner.bad{background:var(--badbg);border-color:#f5c2c2;color:#7f1d1d}.banner.warn{background:var(--warnbg);border-color:#f3dc9f;color:#6b4300}.banner.ok{background:var(--okbg);border-color:#b8e6c9;color:#0b5132}
.steps{display:flex;flex-wrap:wrap;gap:0;margin:12px 0 20px;background:var(--card);border:1px solid var(--line);border-radius:999px;padding:4px;width:fit-content;max-width:100%}
.step{padding:6px 14px;border-radius:999px;font-size:13px;color:var(--muted);position:relative}
.step.done{color:var(--ok)}.step.done:before{content:"\\2713 "}.step.now{background:var(--brand);color:#fff;font-weight:600}
.step.gate{color:var(--human);font-weight:600}.step.gate:after{content:" \\00B7 human";font-size:10px;font-weight:500;opacity:.8}
.step.gate.now{background:var(--human);color:#fff}.step.gate.done{color:var(--ok)}
form.inline{display:inline}input[type=text],textarea,select{font:inherit;padding:8px 10px;border:1px solid #cfd5e3;border-radius:10px;background:#fff}
input[type=text],textarea{width:100%}textarea{min-height:76px}input:focus,textarea:focus,select:focus{outline:2px solid #c7d2fe;border-color:var(--brand)}
button,.btn{font:inherit;font-size:14px;padding:7px 14px;border:1px solid #cfd5e3;border-radius:10px;background:#fff;cursor:pointer;text-decoration:none;color:var(--ink);display:inline-block;font-weight:500}
button:hover,.btn:hover{border-color:var(--brand);color:var(--brand)}
button.primary,.btn.primary{background:var(--brand);border-color:var(--brand);color:#fff}button.primary:hover{background:var(--brand2)}
button.danger{border-color:#f0b4b4;color:var(--bad)}button.danger:hover{background:var(--badbg)}
pre.code{background:#0f172a;color:#e2e8f0;padding:14px;border-radius:10px;overflow-x:auto;font-size:12.5px;white-space:pre}
pre{white-space:pre-wrap;margin:0}details{margin:6px 0}summary{cursor:pointer;color:var(--brand);font-weight:500}
table.grid{width:auto;margin:8px 0}.grid td,.grid th{border:1px solid var(--line)}.grid th{background:#f5f7fb}
.diff{font-family:Consolas,monospace;font-size:12.5px;border:1px solid var(--line);border-radius:10px;overflow:hidden}.diff div{padding:0 10px}
.add{background:#e6f7ec}.del{background:#fdeaea}
.tl{list-style:none;margin:0;padding:0}.tl li{display:grid;grid-template-columns:92px 150px 1fr;gap:12px;padding:10px 6px 10px 14px;border-bottom:1px solid var(--line);border-left:4px solid #d9deea}
.tl li.human{border-left-color:var(--human);background:#fcfaff}.tl li.blocked{border-left-color:var(--bad);background:#fffafa}.tl li.agent{border-left-color:var(--brand)}
.tl li.model{border-left-color:#0891b2}.tl li.knowledge{border-left-color:var(--ok)}.tl li.system{border-left-color:#94a3b8}
.tl .when{color:var(--muted);font-size:12px}.tl .who{font-weight:600;font-size:13px}.tl .txt{font-size:14px}.tl .raw{font-size:12px}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 14px}.tabs a{padding:6px 12px;border-radius:999px;border:1px solid var(--line);text-decoration:none;color:var(--ink);font-size:13px;background:#fff}
.tabs a.on{background:var(--brand);color:#fff;border-color:var(--brand)}
.empty{color:var(--muted);padding:18px;text-align:center}
.fl-wrap{overflow-x:auto;perspective:1700px;margin:4px 0 6px}.flow3d{display:block;width:100%;min-width:900px;height:auto;transform:rotateX(11deg);transform-origin:50% 100%}
.fl-zone{fill:#f7f8fc;stroke:#e4e8f1}.fl-floor{fill:#dfe4ee}.fl-zl{font-size:12px;fill:var(--muted)}
.fl-ed{fill:none;stroke-width:1.6}.fl-ed-idle{stroke:#c9cfdd}.fl-ed-done{stroke:#7cc49b}
.fl-ed-go{stroke:var(--brand);stroke-width:2.4;stroke-dasharray:7 6;animation:fl-flow .9s linear infinite}
.fl-ah-idle{fill:#c9cfdd}.fl-ah-done{fill:#7cc49b}.fl-ah-go{fill:var(--brand)}
.fl-el{font-size:11.5px;fill:var(--muted);paint-order:stroke;stroke:#f7f8fc;stroke-width:4px;stroke-linejoin:round}.fl-el-go{fill:var(--brand);font-weight:700}
.fl-shadow{fill:rgba(20,26,42,.10)}
.fl-f{fill:#fff;stroke:#aab3c7;stroke-width:1}.fl-t{fill:#eef1f7;stroke:#aab3c7;stroke-width:1}.fl-s{fill:#dfe4ee;stroke:#aab3c7;stroke-width:1}
.fl-name{font-size:13px;font-weight:700;fill:var(--muted)}.fl-sub{font-size:11px;fill:var(--muted)}
.fl-gate.fl-idle .fl-f{stroke:#c4b5fd}.fl-gate.fl-idle .fl-name{fill:var(--human)}
.fl-done .fl-f{fill:#e3f6ea;stroke:#7cc49b}.fl-done .fl-t{fill:#d0eedb;stroke:#7cc49b}.fl-done .fl-s{fill:#b7e2c6;stroke:#7cc49b}.fl-done .fl-name{fill:#0b5132}.fl-done .fl-sub{fill:var(--ok)}
.fl-run .fl-f{fill:#4338ca;stroke:#312e81}.fl-run .fl-t{fill:#6366f1;stroke:#312e81}.fl-run .fl-s{fill:#312e81;stroke:#312e81}.fl-run .fl-name{fill:#fff}.fl-run .fl-sub{fill:#e0e7ff}
.fl-wait .fl-f{fill:#7c3aed;stroke:#5b21b6}.fl-wait .fl-t{fill:#a78bfa;stroke:#5b21b6}.fl-wait .fl-s{fill:#5b21b6;stroke:#5b21b6}.fl-wait .fl-name{fill:#fff}.fl-wait .fl-sub{fill:#ede9fe}
.fl-next .fl-f{stroke:var(--brand);stroke-width:1.6;stroke-dasharray:5 3}.fl-next .fl-t{fill:#eef0ff;stroke:var(--brand)}.fl-next .fl-s{fill:#dfe3ff;stroke:var(--brand)}.fl-next .fl-name,.fl-next .fl-sub{fill:var(--brand)}
.fl-fail .fl-f{fill:#fde7e7;stroke:var(--bad)}.fl-fail .fl-t{fill:#f9d0d0;stroke:var(--bad)}.fl-fail .fl-s{fill:#f0b4b4;stroke:var(--bad)}.fl-fail .fl-name,.fl-fail .fl-sub{fill:var(--bad)}
.fl-skip{opacity:.35}
.fl-run .fl-lift,.fl-wait .fl-lift{animation:fl-bob 1.8s ease-in-out infinite}
.fl-run .fl-shadow,.fl-wait .fl-shadow{animation:fl-shad 1.8s ease-in-out infinite;transform-box:fill-box;transform-origin:center}
@keyframes fl-bob{50%{transform:translateY(-6px)}}@keyframes fl-shad{50%{transform:scale(.86);opacity:.55}}@keyframes fl-flow{to{stroke-dashoffset:-13}}
@media(prefers-reduced-motion:reduce){.fl-lift,.fl-shadow,.fl-ed-go{animation:none!important}}
.fl-panel{display:grid;grid-template-columns:1fr 1fr;gap:18px}@media(max-width:900px){.fl-panel{grid-template-columns:1fr}}
.fl-list{margin:0;padding-left:18px}.fl-list li{margin-bottom:8px}
.fl-run{margin:6px 0 0;padding:6px 10px;border-left:3px solid var(--brand);background:#f7f8ff;border-radius:6px}
.fl-legend{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;font-size:13px;color:var(--muted)}
.fl-key{display:inline-block;width:14px;height:14px;border-radius:3px;margin-right:4px;vertical-align:-2px;border:1px solid #aab3c7}
.fl-key-run{background:#4338ca}.fl-key-wait{background:#7c3aed}.fl-key-done{background:#e3f6ea;border-color:#7cc49b}
.fl-key-next{background:#fff;border:1.5px dashed #4338ca}.fl-key-skip{background:#fff;opacity:.4}.fl-key-fail{background:#fde7e7;border-color:#c62828}
.fl-key-rag{width:auto;padding:0 5px;height:auto;font-size:10px;font-weight:700;color:#fff;background:#0e7490;border-color:#0e7490}
.fl-rag rect{fill:#0e7490;stroke:#fff;stroke-width:1.2}.fl-rag text{font-size:8.5px;font-weight:700;fill:#fff;letter-spacing:.4px}
.fl-skip .fl-rag{opacity:.6}
fieldset{border:1px solid var(--line);border-radius:10px;padding:8px 14px;margin:10px 0}legend{font-weight:600;padding:0 6px}
"""


def _mac(label: str) -> str:
    return hmac.new(SECRET, label.encode(), hashlib.sha256).hexdigest()


def _eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _secure(resp: Response) -> Response:
    resp.headers.update({
        "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
        "Referrer-Policy": "same-origin", "Cache-Control": "no-store"})
    return resp


def _plain(msg: str, code: int) -> Response:
    return _secure(Response(msg, status_code=code, media_type="text/plain"))


def _host_ok(host: str) -> bool:
    return host in ALLOWED_HOSTS or bool(LOOPBACK.match(host))


@app.middleware("http")
async def guard(request: Request, call_next):
    global _entry_used
    if not _host_ok(request.headers.get("host", "")):
        return _plain("Bad host header", 400)
    # Login is two steps so that only a person can spend the one-time token: opening the link (GET) shows a Sign in
    # button and changes nothing, so a browser's background preload, a link preview or a scanner cannot use it up;
    # pressing the button (POST /login) spends it and sets the session cookie.
    used = ("Bad or already used login link: each link works once. Restart WEAVE for a new one "
            "(python -m weave web; in Kubernetes: kubectl delete pod weave-0, then read its log).")
    if request.url.path == "/" and request.method == "GET" and "token" in request.query_params:
        if _entry_used or not _eq(request.query_params["token"], ENTRY):
            return _plain(used, 403)
        return _secure(HTMLResponse(
            '<!doctype html><html><head><meta charset="utf-8"><title>Sign in - WEAVE</title>'
            '<link rel="stylesheet" href="/static.css"></head><body><main><div class="card">'
            '<h3>Sign in to WEAVE</h3><p class="muted">This link works once. After you sign in, your session lasts '
            'one working day.</p><form method="post" action="/login">'
            f'<input type="hidden" name="token" value="{e(request.query_params["token"])}">'
            '<button class="primary">Sign in</button></form></div></main></body></html>'))
    if request.url.path == "/login" and request.method == "POST":
        site = request.headers.get("sec-fetch-site")
        if site is not None and site != "same-origin":
            return _plain("Cross-site request blocked", 403)
        token = str((await request.form()).get("token", ""))
        if _entry_used or not _eq(token, ENTRY):
            return _plain(used, 403)
        _entry_used = True
        r = RedirectResponse("/", 303)
        r.set_cookie(COOKIE, _mac("session"), httponly=True, samesite="strict", max_age=8 * 3600)  # one working day
        return _secure(r)
    if request.url.path == "/static.css" and request.method == "GET":  # no data in it; the sign-in page needs it
        return await call_next(request)
    if not _eq(request.cookies.get(COOKIE, ""), _mac("session")):
        return _plain("Not authorised. Open the one-time login link WEAVE printed when it started (in its log).", 403)
    if request.method == "POST":
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site")  # set by the browser itself; pages cannot forge it
        if site is not None and site != "same-origin":
            return _plain("Cross-site request blocked", 403)
        if origin == "null":
            if site != "same-origin":
                return _plain("Bad origin", 403)
        elif origin is not None and not _host_ok(urlparse(origin).netloc):
            return _plain("Bad origin", 403)
    return _secure(await call_next(request))


@app.get("/static.css")
def css():
    return Response(CSS, media_type="text/css")


def _csrf(token: str):
    if not _eq(token, _mac("csrf")):
        raise HTTPException(403, "Bad CSRF token")


HUMAN_STATES = ("await_g1", "await_g2", "await_g3", "escalated")


def _you_badge() -> str:
    """Always visible: how many changes are waiting for a human decision."""
    from . import db
    n = db.one(f"SELECT COUNT(*) n FROM changes WHERE status IN ({','.join('?' * len(HUMAN_STATES))})", HUMAN_STATES)["n"]
    return (f'<a class="you" href="/#you">{n} waiting for your decision</a>' if n else
            '<a class="you none" href="/#you">Nothing waiting for you</a>')


def _page(title: str, body: str, code: int = 200, refresh: int = 0) -> HTMLResponse:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return HTMLResponse(
        f'<!doctype html><html><head><meta charset="utf-8">{meta}<title>{e(title)} - WEAVE</title>'
        f'<link rel="stylesheet" href="/static.css"></head><body><header><a class="brand" href="/">WEAVE<small>AI-validated execution</small></a>'
        f'<nav><a href="/">Changes</a><a href="/live">Live agents</a><a href="/audit">Audit trail</a><a href="/policy">Policy</a>'
        f'<a href="/graph">Code graph</a><a href="/kb">Design docs</a><a href="/rag">RAG</a><a href="/registry">Registry</a></nav>'
        f'<span class="who">Signed in as <b>{e(orchestrator.human())}</b></span>{_you_badge()}</header>'
        f"<main>{body}</main></body></html>", status_code=code)


def _error(msg: str, code: int = 400) -> HTMLResponse:
    return _page("Error", f'<div class="banner bad">{e(msg)}</div><a class="btn" href="/">Back</a>', code)


def _post(action: str, label: str, cls: str = "", extra: str = "") -> str:
    return (f'<form class="inline" method="post" action="{action}"><input type="hidden" name="csrf" value="{_mac("csrf")}">'
            f'{extra}<button class="{cls}">{e(label)}</button></form>')


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _badge(text: str, cls: str = "") -> str:
    return f'<span class="badge {cls}">{e(text)}</span>'


def _valid_doc(doc_id: str) -> dict:
    d = store.get_doc(doc_id) if SLUG.match(doc_id) else None
    if not d:
        raise HTTPException(404, "Unknown document")
    return d


def _valid_commit(doc_id: str, h: str) -> dict:
    c = store.get_commit(h) if store.HEX64.match(h) else None
    if not c or c["doc_id"] != doc_id:
        raise HTTPException(404, "Unknown commit")
    return c


from . import console, flow_pages, kb_pages, live_pages, rag_pages, registry_pages  # noqa: E402,F401  (registers the page routes)
from .cell import orchestrator  # noqa: E402


def run(port: int = 8765):
    import uvicorn
    ALLOWED_HOSTS.update({f"127.0.0.1:{port}", f"localhost:{port}"})
    # In a container: WEAVE_BIND=0.0.0.0 so the port can be published or forwarded, and WEAVE_ALLOWED_HOSTS lists the
    # extra Host headers (host or host:port, comma-separated) the console answers to, such as an ingress hostname.
    # Binding wider never widens the Host allowlist: any other name still gets 400.
    extra = [h.strip() for h in os.environ.get("WEAVE_ALLOWED_HOSTS", "").split(",") if h.strip()]
    ALLOWED_HOSTS.update(extra)
    ns = os.environ.get("WEAVE_NAMESPACE")
    if ns and not extra:
        # In Kubernetes the pod's own port means nothing on the user's machine (and may belong to something else
        # there), so print the port-forward to run rather than a link that looks ready to click.
        print(f"\nWEAVE console is running in namespace {ns}. Sign in once through a port-forward:\n"
              f"  kubectl -n {ns} port-forward svc/weave <local-port>:{port}\n"
              f"  then open http://localhost:<local-port>/?token={ENTRY} and press Sign in\n"
              f"(deploy/tenant.ps1 login <user> does all of this.)\n")
    else:
        base = f"https://{extra[0]}" if extra else f"http://127.0.0.1:{port}"
        print(f"\nWEAVE console is running. Open this URL once, then press Sign in (the link then stops working):\n"
              f"  {base}/?token={ENTRY}\n")
    orchestrator.resume_all()
    orchestrator.watch_knowledge()
    orchestrator.watch_prs()
    uvicorn.run(app, host=os.environ.get("WEAVE_BIND", "127.0.0.1"), port=port, log_level="warning")
