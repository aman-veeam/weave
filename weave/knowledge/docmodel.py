"""Sections, diffs and summaries. All local, no LLM call."""
import re


def sections(blocks):
    """Group blocks under their heading path, e.g. 'Design > Storage'."""
    out, stack = [], []
    cur = {"title": "(intro)", "text": []}
    for b in blocks:
        if b["t"].startswith("h"):
            if cur["text"] or cur["title"] != "(intro)":
                out.append(cur)
            lvl = int(b["t"][1])
            stack = [s for s in stack if s[0] < lvl] + [(lvl, b["x"])]
            cur = {"title": " > ".join(s[1] for s in stack), "text": []}
        else:
            cur["text"].append(b["x"])
    if cur["text"] or cur["title"] != "(intro)":
        out.append(cur)
    return [{"title": s["title"], "text": "\n".join(s["text"]).strip()} for s in out]


def to_markdown(blocks) -> str:
    out, prev_row = [], False
    for b in blocks:
        if b["t"] == "row":
            cells = b.get("cells") or [b["x"]]
            line = "| " + " | ".join(cells) + " |"
            if prev_row:
                out[-1] += "\n" + line
            else:
                out.append(line + "\n|" + "---|" * len(cells))
            prev_row = True
            continue
        prev_row = False
        if b["t"].startswith("h"):
            out.append("#" * int(b["t"][1]) + " " + b["x"])
        elif b["t"] == "li":
            out.append("- " + b["x"])
        elif b["t"] == "code":
            out.append("```\n" + b["x"] + "\n```")
        else:
            out.append(b["x"])
    return "\n\n".join(out)


def _keyed(secs):
    seen, out = {}, {}
    for s in secs:
        n = seen.get(s["title"], 0)
        seen[s["title"]] = n + 1
        out[(s["title"], n)] = s["text"]
    return out


def diff(old, new):
    o, n = _keyed(old), _keyed(new)
    return {
        "added": [k[0] for k in n if k not in o][:20],
        "removed": [k[0] for k in o if k not in n][:20],
        "changed": [k[0] for k in n if k in o and o[k] != n[k]][:20],
        "old_count": len(o),
    }


KEY_POINTS = [
    ("Decisions", r"\b(decid\w*|chose|chosen|selected|adopt\w*|we (will )?use)\b"),
    ("Reasons and trade-offs", r"\b(because|trade-?offs?|rather than|so that|in order to)\b"),
    ("Alternatives considered", r"\b(alternatives?|rejected|considered|instead of)\b"),
    ("Risks and failure handling", r"\b(risks?|failure modes?|failovers?|outages?|bottlenecks?|falls? back|downsides?|mitigat\w*)\b"),
    ("Requirements and limits", r"\b(must|shall|required|requirements?|sla|slo|p99|latency|throughput|limit\w*)\b"),
]


def _sentences(text: str):
    for line in text.split("\n"):
        for s in re.split(r"(?<=[.!?])\s+", line.strip()):
            if s:
                yield s


def design_summary(secs):
    """Extractive summary: picks real sentences from the document. No AI, nothing is rewritten."""
    outline = []
    for s in secs:
        first = next(_sentences(s["text"]), "")
        outline.append((s["title"], first[:200] + ("..." if len(first) > 200 else "")))
    points, seen = {}, set()
    for label, pat in KEY_POINTS:
        found = []
        for s in secs:
            for sent in _sentences(s["text"]):
                if sent not in seen and 25 <= len(sent) <= 400 and re.search(pat, sent, re.I):
                    found.append((s["title"], sent))
                    seen.add(sent)
                    if len(found) == 4:
                        break
            if len(found) == 4:
                break
        if found:
            points[label] = found
    return {"outline": outline, "points": points, "words": sum(len(s["text"].split()) for s in secs)}


def summarize(secs, stats, has_prev: bool) -> str:
    titles = [s["title"].split(" > ")[-1] for s in secs]
    more = f" (+{len(titles) - 6} more)" if len(titles) > 6 else ""
    parts = [f"{len(secs)} sections: {', '.join(titles[:6])}{more}."]
    if has_prev:
        parts.append(f"Changes: {len(stats['added'])} added, {len(stats['changed'])} changed, "
                     f"{len(stats['removed'])} removed.")
    first = next((s["text"] for s in secs if s["text"]), "")
    first = re.sub(r"\s+", " ", first)
    if first:
        parts.append("Opens with: " + first[:180] + ("..." if len(first) > 180 else ""))
    return " ".join(parts)
