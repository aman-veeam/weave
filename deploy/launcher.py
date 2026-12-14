"""WEAVE launcher: pick a user on a web page and it signs you in to that user's WEAVE (one tenant per user).

Runs on 127.0.0.1 only. Open (in the background, with a page that refreshes itself) signs in by restarting the tenant's pod (each sign-in link works once and lives in the
running process), port-forwarding a free local port and redirecting your browser to the link. Add user calls
deploy/tenant.ps1. Standard library only; uses kubectl's context given by --context.
"""
import argparse
import html
import http.server
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,38}[a-z0-9])?$")


def clean_name(raw):
    """Kubernetes names are lowercase only: accept any case, turn spaces and underscores into dashes."""
    return re.sub(r"[\s_]+", "-", raw.strip().lower())
TOKEN_RE = re.compile(r"token=([A-Za-z0-9_-]+)")
TENANT_SCRIPT = Path(__file__).resolve().parent / "tenant.ps1"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

CONTEXT = None
CSRF = secrets.token_urlsafe(24)
FORWARDS = {}          # user -> (Popen, port)
LOCK = threading.Lock()  # one slow action at a time keeps kubectl output and port choices simple
LOCK_JOBS = threading.Lock()


def kubectl(*args, check=True, timeout=600):
    cmd = ["kubectl"] + (["--context", CONTEXT] if CONTEXT else []) + list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW)
    if check and r.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout


def free_port(start=18765):
    for p in range(start, start + 200):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("no free local port")


def port_open(p):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", p)) == 0


def stop_forward(user):
    old = FORWARDS.pop(user, None)
    if old and old[0].poll() is None:
        subprocess.run(["taskkill", "/PID", str(old[0].pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)


def tenants():
    import json
    items = json.loads(kubectl("get", "namespaces", "-l", "weave.io/tenant", "-o", "json")).get("items", [])
    rows = []
    for n in items:
        ns, user = n["metadata"]["name"], n["metadata"]["labels"]["weave.io/tenant"]
        out = kubectl("-n", ns, "get", "statefulset", "weave", "-o", "json", check=False)
        state, backend = "removed (data kept)", ""
        if out.strip():
            sts = json.loads(out)
            env = {e["name"]: e.get("value", "") for e in sts["spec"]["template"]["spec"]["containers"][0].get("env", [])}
            backend = env.get("WEAVE_BACKEND", "")
            if sts["spec"].get("replicas") == 0:
                state = "suspended"
            elif (sts.get("status", {}).get("readyReplicas") or 0) >= 1:
                state = "running"
            else:
                state = "starting"
        rows.append({"user": user, "ns": ns, "state": state, "backend": backend})
    return sorted(rows, key=lambda r: r["user"])


def open_tenant(user, job):
    """Fresh one-time sign-in link for the user's WEAVE, behind a local port-forward. Returns the URL."""
    ns = f"weave-u-{user}"
    kubectl("get", "namespace", ns)
    stop_forward(user)
    job["step"] = "restarting WEAVE for a fresh sign-in link"
    kubectl("-n", ns, "delete", "pod", "weave-0", "--wait=true", "--ignore-not-found")
    job["step"] = "waiting for WEAVE to start (the first start loads the search models)"
    kubectl("-n", ns, "rollout", "status", "statefulset/weave", "--timeout=420s", check=False)
    kubectl("-n", ns, "wait", "--for=condition=Ready", "pod/weave-0", "--timeout=420s")
    job["step"] = "reading the sign-in link"
    token = None
    for _ in range(30):
        log = kubectl("-n", ns, "logs", "weave-0", "-c", "weave", check=False)
        found = TOKEN_RE.findall(log)
        if found:
            token = found[-1]
            break
        time.sleep(2)
    if not token:
        raise RuntimeError(f"WEAVE started but printed no sign-in link. Check: kubectl -n {ns} logs weave-0 -c weave")
    job["step"] = "opening the connection"
    port = free_port()
    cmd = ["kubectl"] + (["--context", CONTEXT] if CONTEXT else []) + ["-n", ns, "port-forward", "svc/weave", f"{port}:8765"]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    FORWARDS[user] = (proc, port)
    for _ in range(40):
        if port_open(port):
            return f"http://localhost:{port}/?token={token}"
        time.sleep(0.5)
    stop_forward(user)
    raise RuntimeError(f"port-forward to {ns} did not come up")


def add_tenant(user):
    r = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(TENANT_SCRIPT), "add", user],
                       capture_output=True, text=True, timeout=900, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-600:])


JOBS = {}  # (kind, user) -> {"state": working|done|error, "step", "url", "error"}


def start_job(kind, user):
    """Run Open or Add in the background so the browser is never left waiting. A second click joins the running job."""
    key = (kind, user)
    with LOCK_JOBS:
        job = JOBS.get(key)
        if job and job["state"] == "working":
            return key
        job = JOBS[key] = {"state": "working", "step": "starting", "url": None, "error": None}

    def run():
        try:
            with LOCK:
                if kind == "add":
                    job["step"] = "creating the namespace and installing WEAVE (about a minute)"
                    add_tenant(user)
                else:
                    job["url"] = open_tenant(user, job)
            job["state"] = "done"
        except Exception as e:
            job["state"], job["error"] = "error", str(e)

    threading.Thread(target=run, daemon=True).start()
    return key


WAIT = """<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="2"><title>WEAVE: working</title>
<style>body{{font:16px system-ui,sans-serif;max-width:560px;margin:80px auto;padding:0 16px;color:#1b1f24}}
.step{{color:#57606a}} a{{color:#1f6feb}}</style>
<h2>{what} {user}...</h2><p class="step">{step}</p>
<p>This page refreshes by itself and takes you there when it is ready. <a href="/">Back to the list</a></p>
"""

PAGE = """<!doctype html><meta charset="utf-8"><title>WEAVE: choose a user</title>
<style>
body{{font:16px system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 16px;color:#1b1f24}}
h1{{margin-bottom:4px}} p.sub{{color:#57606a;margin-top:0}}
.card{{display:flex;align-items:center;justify-content:space-between;border:1px solid #d0d7de;border-radius:8px;padding:14px 18px;margin:10px 0}}
.name{{font-weight:600;font-size:18px}} .meta{{color:#57606a;font-size:13px}}
.running{{color:#1a7f37}} .suspended,.starting{{color:#9a6700}}
button{{font:inherit;padding:8px 18px;border-radius:6px;border:1px solid #1f6feb;background:#1f6feb;color:#fff;cursor:pointer}}
button:disabled{{background:#8c959f;border-color:#8c959f;cursor:not-allowed}}
input[type=text]{{font:inherit;padding:8px;border:1px solid #d0d7de;border-radius:6px}}
.err{{background:#ffebe9;border:1px solid #ff8182;padding:10px 14px;border-radius:6px;white-space:pre-wrap}}
.note{{color:#57606a;font-size:13px}}
</style>
<h1>WEAVE</h1><p class="sub">Choose a user. Each one has its own isolated WEAVE (own data, audit trail and approvals).</p>
{error}{cards}
<h3>Add a user</h3>
<form method="post" action="/add"><input type="hidden" name="csrf" value="{csrf}">
<input type="text" name="user" placeholder="name, for example Rapid Workload" required maxlength="40">
<button type="submit">Add user</button></form>
<p class="note">Adding takes about a minute. Opening a user restarts their WEAVE to get a fresh one-time sign-in link, so any
change in progress resumes after the restart. Keep this window open: it holds the connections to the users you opened.</p>
"""
CARD = """<div class="card"><div><div class="name">{user}</div>
<div class="meta">namespace {ns} &middot; model {backend} &middot; <span class="{state_cls}">{state}</span></div></div>
<form method="post" action="/open"><input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="user" value="{user}"><button type="submit"{disabled}>Open</button></form></div>"""


def render(error=""):
    try:
        rows = tenants()
    except Exception as e:  # cluster down: show it on the page instead of a blank error
        rows, error = [], error or f"Cannot read the cluster: {e}"
    cards = "".join(CARD.format(user=html.escape(r["user"]), ns=html.escape(r["ns"]), backend=html.escape(r["backend"] or "?"),
                                state=html.escape(r["state"]), state_cls=r["state"].split()[0], csrf=CSRF,
                                disabled="" if r["state"] in ("running", "starting") else " disabled") for r in rows)
    if not rows:
        cards = "<p>No users yet. Add one below.</p>"
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    return PAGE.format(error=err, cards=cards, csrf=CSRF).encode()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "weave-launcher"

    def log_message(self, fmt, *a):
        sys.stderr.write("launcher: " + fmt % a + "\n")

    def _host_ok(self):
        return self.headers.get("Host", "") in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", location=None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionError, TimeoutError):
            pass  # the browser closed the tab or gave up; nothing to tell it

    def do_GET(self):
        if not self._host_ok():
            return self._send(400, b"bad host")
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/wait":
            return self._wait(urllib.parse.parse_qs(url.query))
        if url.path != "/":
            return self._send(404, b"not found")
        self._send(200, render())

    def _wait(self, query):
        kind, user = (query.get("kind") or [""])[0], clean_name((query.get("user") or [""])[0])
        job = JOBS.get((kind, user))
        if job is None or job["state"] == "done" and kind == "add":
            JOBS.pop((kind, user), None)
            return self._send(303, location="/")
        if job["state"] == "working":
            what = "Adding" if kind == "add" else "Opening"
            return self._send(200, WAIT.format(what=what, user=html.escape(user), step=html.escape(job["step"])).encode())
        JOBS.pop((kind, user), None)  # a sign-in link works once, so it is handed over once
        if job["state"] == "error":
            return self._send(500, render(f"{kind.capitalize()} {user} failed: {job['error']}"))
        self._send(303, location=job["url"])

    def do_POST(self):
        if not self._host_ok():
            return self._send(400, b"bad host")
        length = min(int(self.headers.get("Content-Length") or 0), 4096)
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        user = clean_name((form.get("user") or [""])[0])
        if not secrets.compare_digest((form.get("csrf") or [""])[0], CSRF):
            return self._send(403, b"bad csrf token")
        if self.path not in ("/open", "/add") or not NAME_RE.match(user):
            return self._send(400, render("The name can use letters, digits, spaces and dashes (at most 40), and must start and end with a letter or digit."))
        kind = self.path[1:]
        start_job(kind, user)
        self._send(303, location=f"/wait?kind={kind}&user={urllib.parse.quote(user)}")


def main():
    global CONTEXT
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--context", help="kubectl context to use (default: the current one)")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    CONTEXT = a.context
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    url = f"http://127.0.0.1:{a.port}/"
    print(f"WEAVE launcher on {url}  (kubectl context: {CONTEXT or 'current'}). Ctrl+C to stop.", flush=True)
    if not a.no_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for u in list(FORWARDS):
            stop_forward(u)


if __name__ == "__main__":
    main()
