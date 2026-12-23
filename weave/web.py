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
:root{--bg:#f8f8f9;--card:#fff;--ink:#1f2229;--muted:#626469;--line:#e9e9ea;--brand:#01804a;--brand2:#006a3d;
--ok:#009e48;--okbg:#f1fef5;--warn:#b4500f;--warnbg:#fef9f6;--bad:#ed2c3d;--badbg:#fef8f8;--info:#0779a5;--infobg:#e8f6fc;
--human:#f6772c;--humanbg:#fef1ea}
*{box-sizing:border-box}body{font:15px/1.55 "Segoe UI",system-ui,-apple-system,sans-serif;margin:0;background:var(--bg);color:var(--ink)}
a{color:var(--brand)}a:hover{color:var(--brand2)}
header{background:#1f2229;border-bottom:3px solid #91f8b2;color:#fff;padding:0 28px;display:flex;align-items:center;
gap:28px;min-height:58px;flex-wrap:wrap;box-shadow:0 2px 10px rgba(31,34,41,.25)}
header .brand{color:#fff;text-decoration:none;font-weight:800;font-size:20px;letter-spacing:.12em}
header .brand small{display:block;font-size:10px;font-weight:500;letter-spacing:.06em;opacity:.7}
header nav{display:flex;gap:4px;flex-wrap:wrap;flex:1}header nav a{color:#d2d3d4;text-decoration:none;padding:7px 12px;border-radius:8px;font-size:14px}
header nav a:hover{background:rgba(255,255,255,.12);color:#fff}
header .who{color:#d2d3d4;font-size:13px;white-space:nowrap}header .who b{color:#fff}
header .you{background:var(--human);color:#1f2229;padding:7px 14px;border-radius:999px;font-weight:600;font-size:13px;text-decoration:none}
header .you.none{background:rgba(255,255,255,.14);font-weight:400}
main{max-width:1240px;margin:0 auto;padding:24px 28px 60px}h2{margin:4px 0 6px;font-size:24px}h3{margin:0 0 12px;font-size:17px}h4{margin:18px 0 8px;font-size:14px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin-bottom:18px;box-shadow:0 1px 3px rgba(31,34,41,.06)}
.card.you{border:2px solid var(--human);background:linear-gradient(180deg,#fef9f6,#fff)}
.card.you h3:before{content:"YOUR DECISION";display:inline-block;background:var(--human);color:#1f2229;font-size:11px;letter-spacing:.08em;padding:2px 8px;border-radius:999px;margin-right:10px;vertical-align:2px}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:18px}@media(max-width:900px){.cols{grid-template-columns:1fr}}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px;margin-bottom:18px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px}.stat b{display:block;font-size:26px}.stat span{color:var(--muted);font-size:13px}
table{width:100%;border-collapse:collapse}th{font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:600}
td,th{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}tr:last-child td{border-bottom:0}
.kv td:first-child{color:var(--muted);width:190px}.small{font-size:13px}.muted{color:var(--muted);font-size:13px}
.badge{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600;background:#e9e9ea;color:#35383e;margin:1px 4px 1px 0;white-space:nowrap}
.badge.ok,.ok{background:var(--okbg);color:#01804a}.badge.warn,.warn{background:var(--warnbg);color:var(--warn)}
.badge.bad,.bad{background:var(--badbg);color:var(--bad)}.badge.info{background:var(--infobg);color:var(--info)}.badge.human{background:var(--humanbg);color:#b4500f}
.banner{padding:12px 16px;border-radius:12px;margin-bottom:16px;border:1px solid transparent}
.banner.bad{background:var(--badbg);border-color:#f15b68;color:#7a1620}.banner.warn{background:var(--warnbg);border-color:#f89256;color:#7a3a0a}.banner.ok{background:var(--okbg);border-color:#9cd8be;color:#253b17}
.steps{display:flex;flex-wrap:wrap;gap:0;margin:12px 0 20px;background:var(--card);border:1px solid var(--line);border-radius:999px;padding:4px;width:fit-content;max-width:100%}
.step{padding:6px 14px;border-radius:999px;font-size:13px;color:var(--muted);position:relative}
.step.done{color:#01804a}.step.done:before{content:"\\2713 "}.step.now{background:var(--brand);color:#fff;font-weight:600}
.step.gate{color:#b4500f;font-weight:600}.step.gate:after{content:" \\00B7 human";font-size:10px;font-weight:500;opacity:.8}
.step.gate.now{background:var(--human);color:#1f2229}.step.gate.done{color:#01804a}
form.inline{display:inline}input[type=text],textarea,select{font:inherit;padding:8px 10px;border:1px solid #d2d3d4;border-radius:10px;background:#fff}
input[type=text],textarea{width:100%}textarea{min-height:76px}input:focus,textarea:focus,select:focus{outline:2px solid #9cd8be;border-color:var(--brand)}
button,.btn{font:inherit;font-size:14px;padding:7px 14px;border:1px solid #d2d3d4;border-radius:10px;background:#fff;cursor:pointer;text-decoration:none;color:var(--ink);display:inline-block;font-weight:500}
button:hover,.btn:hover{border-color:var(--brand);color:var(--brand)}
button.primary,.btn.primary{background:var(--brand);border-color:var(--brand);color:#fff}button.primary:hover{background:var(--brand2)}
button.danger{border-color:#f15b68;color:var(--bad)}button.danger:hover{background:var(--badbg)}
pre.code{background:#1f2229;color:#e9e9ea;padding:14px;border-radius:10px;overflow-x:auto;font-size:12.5px;white-space:pre}
pre{white-space:pre-wrap;margin:0}details{margin:6px 0}summary{cursor:pointer;color:var(--brand);font-weight:500}
table.grid{width:auto;margin:8px 0}.grid td,.grid th{border:1px solid var(--line)}.grid th{background:#f8f8f9}
.diff{font-family:Consolas,monospace;font-size:12.5px;border:1px solid var(--line);border-radius:10px;overflow:hidden}.diff div{padding:0 10px}
.add{background:#f1fef5}.del{background:#fef8f8}
.tl{list-style:none;margin:0;padding:0}.tl li{display:grid;grid-template-columns:92px 150px 1fr;gap:12px;padding:10px 6px 10px 14px;border-bottom:1px solid var(--line);border-left:4px solid #d2d3d4}
.tl li.human{border-left-color:var(--human);background:#fef9f6}.tl li.blocked{border-left-color:var(--bad);background:#fef8f8}.tl li.agent{border-left-color:var(--brand)}
.tl li.model{border-left-color:#0779a5}.tl li.knowledge{border-left-color:var(--ok)}.tl li.system{border-left-color:#a5a7a9}
.tl .when{color:var(--muted);font-size:12px}.tl .who{font-weight:600;font-size:13px}.tl .txt{font-size:14px}.tl .raw{font-size:12px}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 14px}.tabs a{padding:6px 12px;border-radius:999px;border:1px solid var(--line);text-decoration:none;color:var(--ink);font-size:13px;background:#fff}
.tabs a.on{background:var(--brand);color:#fff;border-color:var(--brand)}
.empty{color:var(--muted);padding:18px;text-align:center}
.fl-wrap{overflow-x:auto;margin:10px 0 6px;border:1px solid #e9e9ea;border-radius:12px;background:#fff}
.flow3d{display:block;width:100%;min-width:900px;height:auto}
.flow3d text{font-family:"Segoe UI",Helvetica,Verdana,sans-serif}
.fl-zone{fill:#f8f8f9;stroke:#e9e9ea}.fl-zl{font-size:11px;font-weight:600;letter-spacing:.08em;fill:#a5a7a9}
.fl-ed{fill:none;stroke-width:1.6;transition:stroke .15s}.fl-ed-idle{stroke:#bcbdbf}.fl-ed-done{stroke:#3cb783}
.fl-ed-go{stroke:#01804a;stroke-width:2.4;stroke-dasharray:7 6;animation:fl-flow .9s linear infinite}
.fl-ah-idle{fill:#bcbdbf}.fl-ah-done{fill:#3cb783}.fl-ah-go{fill:#01804a}
.fl-el{font-size:11.5px;fill:#626469;paint-order:stroke;stroke:#f8f8f9;stroke-width:4px;stroke-linejoin:round}.fl-el-go{fill:#01804a;font-weight:700}
.fl-node{cursor:pointer;outline:none;filter:drop-shadow(0 1px 2px rgba(31,34,41,.14));transition:opacity .15s}
.flow3d:has(.fl-node:hover) .fl-node:not(:hover){opacity:.55}
.fl-node:hover{filter:drop-shadow(0 3px 6px rgba(31,34,41,.22))}
.fl-ring,.fl-ring-c{fill:none;stroke:#3cb783;stroke-width:2.5;opacity:0;transition:opacity .15s}
.fl-node:hover .fl-ring,.fl-node:focus-visible .fl-ring,.fl-node:hover .fl-ring-c,.fl-node:focus-visible .fl-ring-c{opacity:.7}
.fl-f{fill:#fff;stroke:#d2d3d4;stroke-width:1.2}
.fl-name{font-size:13px;font-weight:600;fill:#35383e}.fl-sub{font-size:11px;fill:#797a7f}
.fl-gate .fl-sub{fill:#b4500f}.fl-end .fl-f{fill:#4c4e54;stroke:#35383e}
.fl-i-bg{fill:#1a9e66}.fl-i-fg{fill:none;stroke:#fff;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.fl-i-hollow{fill:none;stroke:#bcbdbf;stroke-width:1.6}.fl-i-dash{stroke:#3cb783;stroke-dasharray:3 2.5}.fl-i-arrow{fill:none;stroke:#3cb783;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.fl-i-ring{fill:none;stroke:rgba(255,255,255,.3);stroke-width:2.2}.fl-spin{fill:none;stroke:#fff;stroke-width:2.2;stroke-linecap:round;stroke-dasharray:14 40;transform-box:fill-box;transform-origin:center;animation:fl-rot .9s linear infinite}
.fl-done .fl-f{fill:#f6fbf9;stroke:#9cd8be}.fl-done .fl-name{fill:#253b17}.fl-done .fl-sub{fill:#01804a}.fl-end.fl-done .fl-f{fill:#01804a;stroke:#01804a}
.fl-run .fl-f{fill:#01804a;stroke:#01804a}.fl-run .fl-name{fill:#fff}.fl-run .fl-sub{fill:#c6eddd}
.fl-run .fl-ring{stroke:#3cb783;opacity:.9;animation:fl-pulse 1.6s ease-in-out infinite}
.fl-wait .fl-f{fill:#fef1ea;stroke:#f89256;stroke-width:1.6}.fl-wait .fl-name{fill:#7a3a0a}.fl-wait .fl-sub{fill:#b4500f}.fl-wait .fl-i-bg{fill:#f6772c}
.fl-wait .fl-ring{stroke:#f89256;opacity:.9;animation:fl-pulse 1.6s ease-in-out infinite}
.fl-next .fl-f{fill:#fff;stroke:#3cb783;stroke-width:1.6;stroke-dasharray:5 3}.fl-next .fl-name{fill:#01804a}.fl-next .fl-sub{fill:#1a9e66}
.fl-fail .fl-f{fill:#fef8f8;stroke:#ed2c3d;stroke-width:1.6}.fl-fail .fl-name{fill:#b21f2d}.fl-fail .fl-sub{fill:#ed2c3d}.fl-fail .fl-i-bg{fill:#ed2c3d}
.fl-skip{opacity:.4}
@keyframes fl-pulse{50%{opacity:.25}}@keyframes fl-rot{to{transform:rotate(360deg)}}@keyframes fl-flow{to{stroke-dashoffset:-13}}
@media(prefers-reduced-motion:reduce){.fl-spin,.fl-ring,.fl-ed-go{animation:none!important}}
.fl-panel{display:grid;grid-template-columns:1fr 1fr;gap:18px}@media(max-width:900px){.fl-panel{grid-template-columns:1fr}}
.fl-list{margin:0;padding-left:18px}.fl-list li{margin-bottom:8px}
.fl-run-row,.fl-run{margin:6px 0 0;padding:6px 10px;border-left:3px solid #01804a;background:#f6fbf9;border-radius:6px}
.fl-run a{color:#01804a}
.fl-details{margin:0 0 14px;scroll-margin-top:70px}
.fl-default{padding:10px 14px;border:1px dashed #d2d3d4;border-radius:10px;color:#797a7f;font-size:13px;background:#f8f8f9}
.fl-pane{display:none;padding:12px 16px;border:1px solid #9cd8be;border-left:4px solid #01804a;border-radius:10px;background:#f6fbf9}
.fl-pane p{margin:8px 0}.fl-pane h4{margin:12px 0 6px}.fl-ph{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.fl-kind{font-size:11px;font-weight:600;letter-spacing:.05em;text-transform:uppercase;color:#626469;background:#e9e9ea;padding:2px 8px;border-radius:999px}
.fl-x{margin-left:auto;font-size:22px;line-height:1;text-decoration:none;color:#797a7f}.fl-x:hover{color:#ed2c3d}
.fl-pane a{color:#01804a}
.fl-legend{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.fl-pill{display:inline-flex;align-items:center;gap:6px;padding:3px 10px 3px 6px;border-radius:999px;border:1px solid #d2d3d4;background:#fff;font-size:12px;color:#4c4e54;text-decoration:none}
.fl-pill i{display:inline-block;width:12px;height:12px;border-radius:50%;box-sizing:border-box;font-style:normal}
.fl-pill-run{background:#01804a;border-color:#01804a;color:#fff}.fl-pill-run i{background:#fff;opacity:.9}
.fl-pill-wait{background:#fef1ea;border-color:#f89256;color:#7a3a0a}.fl-pill-wait i{background:#f6772c}
.fl-pill-done{background:#f6fbf9;border-color:#9cd8be;color:#253b17}.fl-pill-done i{background:#1a9e66}
.fl-pill-next i{border:1.5px dashed #3cb783}.fl-pill-fail{background:#fef8f8;border-color:#ed2c3d;color:#b21f2d}.fl-pill-fail i{background:#ed2c3d}
.fl-pill-skip{opacity:.55}.fl-pill-skip i{border:1.5px solid #bcbdbf}
.fl-pill-rag i{width:auto;height:auto;border-radius:7px;padding:0 5px;font-size:9px;font-weight:700;background:#0e7490;color:#fff;line-height:14px}
.fl-rag rect{fill:#0e7490;stroke:#fff;stroke-width:1.2}.fl-rag text{font-size:8.5px;font-weight:700;fill:#fff;letter-spacing:.4px}
.fl-skip .fl-rag{opacity:.6}
input.wide{width:100%}input.money{width:90px}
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
