"""Gateway guards beyond secrets: PII in model input, and grounding and scope of model output.

Input: personal data is redacted from every prompt the same way secrets are, as `[REDACTED PII:<type>]`. WEAVE sends
source code to external models, and code is full of digit runs (hashes, UUIDs, timestamps, ids), so every detector
is anchored on word boundaries and, where the format has a checksum, validated with it (Luhn for cards, Verhoeff
for Aadhaar, mod 97 for IBAN). Formats with no checksum (phones, bare Aadhaar) need a separator, a country prefix
or a nearby keyword. A missed number is cheaper than a mangled source file, so the detectors lean towards precision.

Output: a finish report's findings and citations must point at a real file and line in the change's worktree
(or the cell repo before one exists), and a writer agent may only list files inside its write scope. Failures are
marked and recorded, never dropped: an ungrounded blocker still blocks, because hiding it would be worse than
showing a doubtful one. The policy engine already stops out-of-scope writes; the scope check is a second line that
catches a report that claims them.
"""
import re
from pathlib import Path

from .. import db
from . import audit, policy

# ---- PII detectors --------------------------------------------------------------------------------------------

_D = r"(?<![\w.+-])"          # not inside an identifier, a version number or a signed number
_END = r"(?![\w-]|\.\d)"       # a sentence-ending dot is fine; "1.5" and "ab-12" are not

PLACEHOLDER_DOMAINS = ("example.com", "example.org", "example.net", "localhost", "test", "invalid", "example")
NOREPLY_LOCALS = {"noreply", "no-reply", "donotreply", "git"}  # git trailers and ssh remotes (git@github.com:org/repo)


def _real_email(m: str) -> bool:
    local, _, domain = m.lower().rpartition("@")
    if local in NOREPLY_LOCALS or domain.endswith("noreply.github.com"):
        return False
    return not any(domain == d or domain.endswith("." + d) for d in PLACEHOLDER_DOMAINS)


def luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


CARD_PREFIX = re.compile(r"4|5[1-5]|2(?:2[2-9]|[3-6]|7[01]|720)|3[47]|3(?:0[0-5]|[68])|35|6011|65|60|8[12]")


def _card(m: str) -> bool:
    d = re.sub(r"\D", "", m)
    return 13 <= len(d) <= 19 and bool(CARD_PREFIX.match(d)) and luhn(d)


_VERHOEFF_D = ["0123456789", "1234067895", "2340178956", "3401289567", "4012395678",
               "5987604321", "6598710432", "7659821043", "8765932104", "9876543210"]
_VERHOEFF_P = ["0123456789", "1576283094", "5803796142", "8916043527", "9453126870",
               "4286573901", "2793806415", "7046913258"]


def verhoeff(digits: str) -> bool:
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = int(_VERHOEFF_D[c][int(_VERHOEFF_P[i % 8][int(ch)])])
    return c == 0


def _aadhaar(m: str) -> bool:
    return verhoeff(re.sub(r"\D", "", m))


def iban(value: str) -> bool:
    s = re.sub(r"\s", "", value).upper()
    if not 15 <= len(s) <= 34:
        return False
    return int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1


def _kw(words: str) -> str:
    return rf"(?i:\b(?:{words})\b)[^\n\d]{{0,24}}"


# (type, regex, validator). The text to redact is group "v" when the pattern has one, else the whole match.
DETECTORS = [
    ("iban", re.compile(r"(?<![A-Za-z0-9_])[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?(?![A-Za-z0-9_])"), iban),
    ("card", re.compile(_D + r"\d(?:[ -]?\d){12,18}" + _END), _card),
    ("ssn", re.compile(_D + r"(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}" + _END), None),
    ("aadhaar", re.compile(_D + r"[2-9]\d{3}[ -]\d{4}[ -]\d{4}" + _END), _aadhaar),
    ("aadhaar", re.compile(_kw("aadhaar|aadhar|uidai|uid") + r"(?P<v>[2-9]\d{11})" + _END), _aadhaar),
    ("pan", re.compile(r"(?<![A-Za-z0-9_])[A-Z]{3}[PCHFABGJLT][A-Z]\d{4}[A-Z](?![A-Za-z0-9_])"), None),
    ("email", re.compile(r"(?<![\w.%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-])"), _real_email),
    # +CC and 8 to 15 digits, with spaces, dots, dashes or brackets in between
    ("phone", re.compile(r"(?<![\w+)\]\n])\+[1-9]\d{0,2}(?:[ .-]?\(?\d{1,5}\)?){2,5}" + _END),
     lambda m: 8 <= len(re.sub(r"\D", "", m)) <= 15),
    # Indian mobile: with +91, 91 or 0 in front, or written 5-5; unseparated needs a keyword in front
    ("phone", re.compile(_D + r"(?:91[ -]?|0)[6-9]\d{4}[ -]?\d{5}" + _END), None),
    ("phone", re.compile(_D + r"[6-9]\d{4}[ -]\d{5}" + _END), None),
    ("phone", re.compile(_kw("phone|mobile|mob|tel|cell|contact|whatsapp|call") + r"(?P<v>[6-9]\d{9})" + _END), None),
    # US: (415) 555-2671 or 415-555-2671
    ("phone", re.compile(_D + r"(?:\(\d{3}\) ?|\d{3}-)\d{3}-\d{4}" + _END), None),
]


def redact_pii(text: str, counts: dict) -> str:
    """Replace PII in text with [REDACTED PII:<type>] and add per-type counts to `counts`."""
    for kind, rx, ok in DETECTORS:
        def sub(m, kind=kind, ok=ok):
            hit = m.group("v") if "v" in rx.groupindex else m.group(0)
            if ok and not ok(hit):
                return m.group(0)
            counts[kind] = counts.get(kind, 0) + 1
            return m.group(0).replace(hit, f"[REDACTED PII:{kind}]") if hit != m.group(0) else f"[REDACTED PII:{kind}]"
        text = rx.sub(sub, text)
    return text


# ---- output guards --------------------------------------------------------------------------------------------

WRITERS = ("development", "test")


def _reports(obj: dict) -> list[dict]:
    """The finish reports in a parsed reply: the args of each `finish` action, or the object itself."""
    if isinstance(obj.get("actions"), list):
        return [a["args"] for a in obj["actions"] if isinstance(a, dict) and a.get("tool") == "finish"
                and isinstance(a.get("args"), dict)]
    return [obj]


def _grounded(root: Path, item: dict, lines: dict) -> bool:
    rel = policy.clean_path(item["file"])
    if rel is None or not (root / rel).is_file():
        return False
    line = item.get("line")
    if line in (None, ""):
        return True
    if isinstance(line, bool) or not str(line).strip().isdigit():
        return False
    if rel not in lines:
        lines[rel] = (root / rel).read_bytes().count(b"\n") + 1
    return 1 <= int(line) <= lines[rel]


def _written(report: dict) -> list[str]:
    files = [f for f in report.get("files", []) if isinstance(f, str)] if isinstance(report.get("files"), list) else []
    tests = report.get("tests") if isinstance(report.get("tests"), list) else []
    return files + [t["file"] for t in tests if isinstance(t, dict) and isinstance(t.get("file"), str) and t["file"]]


def check_output(change_id: str, agent: str, obj: dict) -> dict:
    """Run the output guards on a parsed reply. Marks ungrounded findings in place, records an audit event per
    check that found something to check, and returns the verdicts to store on the model call's trace."""
    from ..cell import cells  # local import: the cell layer imports the gateway, so a top-level one would be a cycle
    ch = db.one("SELECT worktree, cell FROM changes WHERE id=?", (change_id,))
    if not ch or not ch["cell"]:  # unknown change, or intake before a cell was chosen: no repo to check against
        return {}
    cell = cells.get(ch["cell"])
    verdicts = {}
    root = Path(ch["worktree"]) if ch["worktree"] and Path(ch["worktree"]).is_dir() else cell["repo"]
    checked, bad, lines = 0, [], {}
    for report in _reports(obj):
        for key in ("findings", "citations"):
            for item in report.get(key, []) if isinstance(report.get(key), list) else []:
                if isinstance(item, dict) and isinstance(item.get("file"), str) and item["file"].strip():
                    checked += 1
                    if not _grounded(root, item, lines):
                        item["ungrounded"] = True  # kept and flagged: a blocker must still block
                        bad.append(f"{item['file']}:{item.get('line', '')}".rstrip(":"))
    if checked:
        verdicts["output_grounding"] = {"checked": checked, "ungrounded": len(bad)}
        audit.record("gateway", "guardrail.output", change_id, agent=agent, check="grounding", checked=checked,
                     ungrounded=len(bad), items=bad[:10])
    if agent in WRITERS:
        scope = cell.get("scope", {}).get(agent, [])
        pol = policy.rules()["paths"]
        outside = []
        for report in _reports(obj):
            for f in _written(report):
                rel = policy.clean_path(f)
                if rel is None or not policy.matches(rel, scope) or policy.matches(rel, pol["deny"]) \
                        or policy.matches(rel, pol["restricted"]):
                    outside.append(f)
        if outside:
            verdicts["output_scope_violations"] = sorted(set(outside))
            audit.record("gateway", "guardrail.output", change_id, agent=agent, check="scope",
                         violations=sorted(set(outside))[:20])
    return verdicts
