"""Cheap local checks that mark a commit 'needs_review'. Flags never include the secret itself."""
import re

INJECTION = [
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) (instructions|prompts|rules)",
    r"disregard (the )?(previous|above|prior|system)",
    r"you are now (a|an|the)\b",
    r"do not (tell|inform|mention (this )?to) the user",
    r"(run|execute) (this|the following) (command|script|code)",
    r"curl [^|\n]*\|\s*(ba)?sh",
    r"<\s*/?\s*(system|assistant|tool_results|untrusted_data)\s*>",
    r"^\s*\[(assistant|system|user)[^\]\n]*\]\s*$",
]
# Order matters: specific token formats first, the generic key=value rule last. The leading boundary is
# (?<![A-Za-z0-9]) rather than \b, so "ANTHROPIC_API_KEY=..." is caught ("_" is a word character).
SECRETS = [
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", "private key"),
    (r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{20,}", "Anthropic API key"),
    (r"(?<![A-Za-z0-9])sk-(?:proj-)?[A-Za-z0-9_-]{32,}", "API secret key"),
    (r"AKIA[0-9A-Z]{16}", "AWS access key"),
    (r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{30,}", "GitHub token"),
    (r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{30,}", "GitHub token"),
    (r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}", "Slack token"),
    (r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}", "JWT"),
    (r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}=*", "bearer token"),
    (r"(?<=://)[^/\s:@]+:[^/\s@]{3,}(?=@)", "URL credentials"),
    # key = value in any common syntax: KEY=..., "key": "...", 'key': ..., dbPassword: ..., AccountKey=...
    (r"(?i)(?:password|passwd|pwd|secret|api[_-]?key|token|access[_-]?key|account[_-]?key|client[_-]?secret)"
     r"[\"']?\s*[:=]\s*[\"']?(?!\[REDACTED)[^\s\"',;}]{6,}", "credential-like value"),
]
LARGE_CHANGE = 0.7


def scan(secs, old_secs, stats):
    text = "\n".join(s["title"] + "\n" + s["text"] for s in secs)
    flags = []
    if any(re.search(p, text, re.I) for p in INJECTION):
        flags.append("text that tries to instruct an AI agent")
    for pat, label in SECRETS:
        if re.search(pat, text):
            msg = f"possible secret: {label}"
            if msg not in flags:
                flags.append(msg)
    n_old = stats.get("old_count", 0)
    if n_old >= 3 and (len(stats["changed"]) + len(stats["removed"])) / n_old > LARGE_CHANGE:
        flags.append("most of the document changed since the last version")
    return flags
